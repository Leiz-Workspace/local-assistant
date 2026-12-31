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
    "active_content": "tệp có macro, đối tượng nhúng, dữ liệu biểu đồ hoặc liên kết mà tệp "
    "gốc không có",
    "invalid_package": "tệp không phải gói Office hợp lệ",
    "formula_refused": "tệp có công thức không được phép",
    "file_type_mismatch": "nội dung tệp không khớp với đuôi tệp",
    "invalid_name": "tên tệp không hợp lệ",
    "verification_failed": "tệp không qua được bước kiểm tra",
    # ADR-222 §12.9: a failed run keeps no file; a file that does not open or that equals
    # an input is not kept either.
    "program_failed": "chương trình chạy lỗi nên tệp không được giữ",
    "unreadable": "tệp không mở được",
    "no_change": "tệp không khác gì tệp đầu vào",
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
# Code and tables are no prose claim: a fenced block (a "# saved to out.csv" comment), an
# inline code span unless it holds only a file name, and a markdown table row.
FENCE = re.compile(r"(?ms)^[ \t]*(```|~~~).*?(?:^[ \t]*\1[ \t]*$|\Z)")
INLINE_CODE = re.compile(r"`([^`\n]*)`")
CODE_NAME = re.compile(
    r"[^`\n]{1,200}\.(?:" + "|".join(FILE_SUFFIXES) + r")", re.IGNORECASE
)
TABLE_ROW = re.compile(r"^\s*\|")
# Claims, on text folded to lower case ASCII (diacritics removed). Each needs a word edge.
# "đã lưu ý" (noted), "đã ghi nhớ/nhận/đè" and "đã xuất hiện" (appeared) are not file verbs.
# "đã được/bị <verb>" (passive) counts like "đã <verb>".
CLAIM_PATTERNS = (
    r"da (?:duoc |bi )?(?:tao|luu(?! y)|xuat(?! hien)|sua|chinh sua|chinh|cap nhat|them|"
    r"chen|ghi(?! nho| nhan| de)|nhan ban|nhan doi|hoan thanh|hoan tat|hoan thien|xong|"
    r"xoa|doi|thay|di chuyen|sao chep|san sang|lam xong|xu ly|thuc hien|ap dung)",
    r"(?:tao|luu|xuat|sua|chinh|cap nhat|them|lam|xu ly|thuc hien|hoan thien) "
    r"(?:xong|thanh cong)",
    r"san sang (?:de )?tai",
    r"(?:duoi day|day) la (?:tep|file|ban sao|tai lieu)",
    r"created|saved|generated|exported|updated|modified|edited|inserted|duplicated",
    r"added|completed|done|finished|wrote|written|fixed|corrected|deleted|removed",
    r"made|applied|all set",
    r"(?:is|are) (?:now )?ready|(?:ready|available) (?:for|to) download",
    r"here is (?:the|your) (?:file|copy|document|workbook|presentation)",
)
CLAIM = re.compile(r"\b(?:" + "|".join(CLAIM_PATTERNS) + r")\b")
# A bare "Hoàn tất!", "Hoàn thành!", "Xong rồi!" or "Thành công!" that opens a sentence is a
# claim too (leading emoji and symbols are dropped first).
OPENING_CLAIM = re.compile(r"^(?:hoan tat|hoan thanh|xong|thanh cong)\b")
LEADING_SYMBOLS = re.compile(r"^[\W_]+")
# Offers to download, counted apart: an offer of the original or of an input is no claim.
DOWNLOAD_CLAIM = re.compile(
    r"\b(?:(?:co the|hay|moi ban|ban) tai (?:ve|xuong)|tai (?:ve|xuong) (?:tai|o|tep|file|ban)"
    r"|(?:you can|to) download)\b"
)
ORIGINAL = re.compile(r"\b(?:ban goc|tep goc|file goc|original)\b")
# Completion words that claim no file by themselves ("Done reading", "Đã hoàn thành phần
# đọc"); they only count when the answer neither denies a file nor reports a failure.
COMPLETION = re.compile(
    r"^(?:da )?(?:hoan thanh|hoan tat|xong|thanh cong)$|^(?:completed|done|finished)$"
)
FILE_NOUN = re.compile(
    r"\b(?:tep|file|ban sao|tai lieu|bang tinh|ban trinh chieu|workbook|copy|document|"
    r"spreadsheet|presentation|deck)\b"
)
# A negation within four words before a claim or a failure word (in the same clause).
NEGATION = re.compile(
    r"\b(?:khong|chua|chang|cha|not|never|no|cannot|cant|unable|failed|nothing|without|"
    r"zero)\b"
    r"|n't\b"
)
NEGATION_WORDS = 4
# A clause that reports a failure is never a false claim. "Ghi đè" (overwrite) is no failure:
# "tệp gốc không được ghi đè" reassures about the original.
FAILURE = re.compile(
    r"\b(?:bi tu choi|tu choi|khong thanh cong|that bai|bi loi|gap loi|xay ra loi|co loi|"
    r"khong duoc giu|khong giu|khong the|khong tao duoc|chua tao duoc|khong luu duoc|"
    r"chua luu duoc|(?:khong|chua) duoc (?:tao|luu|giu|ghi(?! de))|"
    r"rejected|refused|failed|failure|could not|couldn't|unable|was not|were not|"
    r"wasn't|weren't|not kept|not created|not saved|errors?)\b"
)
# Failure words that a negation before them cancels ("không bị từ chối", "without any
# failure", "không có slide nào bị lỗi").
NEGATABLE = frozenset(
    {
        "bi tu choi",
        "tu choi",
        "that bai",
        "bi loi",
        "gap loi",
        "xay ra loi",
        "co loi",
        "rejected",
        "refused",
        "failed",
        "failure",
        "error",
        "errors",
    }
)
# Error words describe the content ("sửa các ô bị lỗi", "fixed the spelling errors") unless
# the clause is about the run or the file; an edit verb before them makes them an object.
CONTENT_ERRORS = frozenset({"bi loi", "co loi", "error", "errors"})
RUN_SUBJECT = re.compile(
    r"\b(?:tep|file|ban sao|chuong trinh|program|code|script|he thong|system|luu|tao|ghi|"
    r"xuat|save|saving|saved|create|creating|write|writing|export|kiem tra|verif\w*|"
    r"package|output|run|chay)\b"
)
EDIT_VERB = re.compile(
    r"\b(?:sua|chua|fix|fixed|fixing|correct|corrected|khac phuc|repair|repaired)\b"
)
# A failure clause makes the answer honest only when it is about a file or the save, not
# about a slide or another sub-step ("Không thể xóa slide 9").
ABOUT_FILE = re.compile(
    r"\b(?:tep|file|ban sao|tai lieu|bang tinh|ban trinh chieu|workbook|copy|document|"
    r"spreadsheet|presentation|deck|output|luu|tao|ghi|xuat|save|saved|create|created|"
    r"write|written|export|kiem tra|verif\w*|giu|kept)\b"
)
# Clauses: a sentence split on commas, semicolons, colons and joining words.
CLAUSE = re.compile(
    r"\s*[,;:]\s+|\s+(?:nen|va|and|but|nhung|tuy nhien|vi|because|since|while)\s+"
)
# Rule B (code ran and wrote no output at all) needs a strong claim of a made file:
# "đã tạo/lưu/xuất/ghi" right before a file noun (never "… trong tệp", a fact about a file),
# another editing verb with "tệp mới" (VN), a first-person or object-taking making verb with
# a file object (EN), "here is the file", or a made-file name (``made_names``). "5 tasks
# are completed in the file", "đã xuất hiện trong file", "a copy of the dataframe", "your
# document summary" and "I've added up the column" never match.
NOT_A_FILE_COPY = (
    r"(?! (?:\w+ ){0,2}(?:dataframe|df|list|array|dict|series|object|variable|bien|mang|"
    r"danh sach|du lieu|data|chuoi|string|gia tri|values?)\b)"
)
# "the file structure", "your document summary", "a deck outline", "file tạm" (a temporary
# file) are no made file.
NOT_A_MADE_FILE = (
    r"(?! (?:summary|analysis|overview|breakdown|review|contents?|outline|structure|text|"
    r"details|name|names|path|size|format|type|headers?|columns?|layout|tam)\b)"
)
FILE_OBJECT = (
    r"(?:file|copy" + NOT_A_FILE_COPY + r"|document|workbook|spreadsheet|presentation|"
    r"deck)\b" + NOT_A_MADE_FILE
)
STRONG_CLAIM = re.compile(
    r"\bda (?:tao|luu|xuat(?! hien)|ghi(?! de))(?: (?!trong\b|o\b)\w+){0,2} "
    r"(?:tep|file|ban sao"
    + NOT_A_FILE_COPY
    + r"|tai lieu|bang tinh (?:moi|excel))\b"
    + NOT_A_MADE_FILE
    + r"|\bda (?:sua|chinh sua|cap nhat|them|chen|nhan ban|sao chep)\b.*"
    r"\b(?:tep|file|ban sao|tai lieu|bang tinh|workbook) moi\b"
    r"|\b(?:i|we|i've|we've|ive|weve)(?: have)?(?: \w+)? (?:created|saved|generated|"
    r"exported|wrote|written|updated|modified|edited|added|inserted|duplicated)"
    r"(?: \w+){0,3} (?:file|copy" + NOT_A_FILE_COPY + r"|document|workbook|spreadsheet|"
    r"presentation|deck|worksheet|sheet|slides?)s?\b"
    + NOT_A_MADE_FILE
    + r"|\b(?:created|saved|generated|exported|updated|modified|edited|duplicated) "
    r"(?:the |a |an |your |this )?(?:new )?"
    + FILE_OBJECT
    + r"|\bhere(?: is|'s) (?:the|your) (?:\w+ )?"
    + FILE_OBJECT
)
# An offer to download a file is strong too, unless it points at a web site ("tải về file
# mẫu tại microsoft.com") or the original.
STRONG_DOWNLOAD = re.compile(
    r"\b(?:tai (?:ve|xuong)|download)(?: \w+){0,3}? (?:tep|file|ban sao|tai lieu|"
    r"workbook|copy|document|spreadsheet|presentation|deck)\b(?! goc)"
)
WEB_SITE = re.compile(r"https?://|\bwww\.|\b[\w-]+\.(?:com|org|net|io|gov|edu|vn)\b")
# A name is a made file only as the object of a making verb ("đã tạo/lưu X.docx", "lưu
# thành X", "saved X", "created X") or of a pointing verb ("xem X.pptx", documents only),
# with no source word between ("từ, trong, theo, của, from, in, based on …") and within the
# same comma-free clause. "Đã tạo chart.png từ dữ liệu trong bao_cao.docx" makes only
# chart.png.
MAKE_VERB = re.compile(
    r"\b(?:da (?:duoc )?(?:tao|luu(?! y)|xuat(?! hien)|ghi(?! de| nho| nhan))|"
    r"luu (?:thanh|lai|vao|duoi ten|ra)|xuat ra|ghi ra|created|saved|generated|exported|"
    r"wrote|written|save as)\b"
)
POINT_VERB = re.compile(r"\b(?:xem|mo|open|see|tai (?:ve|xuong)|download)\b")
SOURCE_WORDS = frozenset(
    {
        "tu",
        "trong",
        "theo",
        "cua",
        "o",
        "tai",
        "cho",
        "de",
        "voi",
        "giong",
        "mau",
        "from",
        "in",
        "of",
        "on",
        "based",
        "using",
        "with",
        "like",
        "for",
        "per",
        "via",
    }
)
OBJECT_WORDS = 8
OBJECT_CLAUSE = re.compile(r"[,;:]")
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
DASHES = (("–", "-"), ("—", "-"))


# The capitals of Vietnamese for a pattern. In Unicode they stand among the small letters, so a
# range such as "À-Ỹ" also takes "ơ", and "à-ỹ" also takes "Đ" (measured 2026-12-29).
CAPITALS = "A-Z" + "".join(
    chr(code)
    for code in (*range(0xC0, 0x1B1), *range(0x1EA0, 0x1EFA))
    if chr(code).isupper()
)


def fold(text):
    """Lower case, NFC, diacritics removed, đ as d and dashes as "-": the form patterns read."""
    text = unicodedata.normalize("NFD", str(text).replace("đ", "d").replace("Đ", "D"))
    text = "".join(char for char in text if unicodedata.category(char) != "Mn")
    for old, new in DASHES:
        text = text.replace(old, new)
    return " ".join(text.lower().split())


def fold_name(name):
    """A file name as the answer may write it: folded, quotes and dashes unified."""
    text = fold(name)
    for old, new in (("“", '"'), ("”", '"')):
        text = text.replace(old, new)
    return text


def prose(text):
    """The answer without code blocks, non-name inline code and table rows."""
    text = FENCE.sub("\n", str(text or ""))
    text = INLINE_CODE.sub(
        lambda match: (
            match.group(1) if CODE_NAME.fullmatch(match.group(1).strip()) else " "
        ),
        text,
    )
    return "\n".join(line for line in text.splitlines() if not TABLE_ROW.match(line))


@dataclass(frozen=True)
class TurnFiles:
    """The code.run file outcomes of one turn: whether it ran, what it stored and refused.

    ``inputs`` are the program's input names; ``known`` are other names the conversation
    already holds (every attachment of the turn, earlier uploads, names in earlier messages):
    naming them is never a claim of a new file.
    """

    ran: bool = False
    stored: tuple = ()
    rejected: tuple = ()  # (name, code, reason or None)
    inputs: tuple = ()
    known: tuple = ()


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


def turn_files(observations, artifacts=(), inputs=(), known=()):
    """Collect the code.run/file.edit_plan outcomes of a turn from observations and artifacts."""
    ran, stored, rejected = False, [], []
    for observation in observations or ():
        if getattr(observation, "tool", None) not in ("code.run", "file.edit_plan"):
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
    return TurnFiles(ran, tuple(stored), tuple(rejected), tuple(inputs), tuple(known))


def known_names(texts):
    """The file names written in ``texts`` (earlier messages), folded, at most 64."""
    found = []
    for text in texts or ():
        for token in FILE_TOKEN.findall(
            fold_name(text) if isinstance(text, str) else ""
        ):
            token = token.strip(".,;:!?")
            if token and token not in found:
                found.append(token)
            if len(found) >= 64:
                return tuple(found)
    return tuple(found)


def sentences(text):
    """Split the prose of an answer into sentences and lines (folded)."""
    return [
        part for part in (fold(item) for item in SENTENCE.split(prose(text))) if part
    ]


def unquoted(sentence):
    """The sentence without its quoted spans (file content the answer cites)."""
    return " ".join(QUOTED.sub(" ", sentence).split())


def clauses(sentence):
    """The clauses of a folded sentence (commas, semicolons, colons, joining words)."""
    return [part for part in CLAUSE.split(sentence) if part.strip()]


def negated(text, start, words=NEGATION_WORDS):
    """True when one of the ``words`` words before ``start`` negates what follows."""
    before = text[:start].split()[-words:]
    return any(NEGATION.search(word) for word in before)


def clause_failure(clause):
    """True when one clause reports that the run or a file failed.

    A negated failure word ("không bị từ chối", "without any failure"), an error word about
    the content ("sửa các ô bị lỗi", "fixed the errors", "các đoạn bị lỗi font") and a
    statement about the original ("tệp gốc không được ghi đè", "the original was not
    modified") are no failure report.
    """
    if ORIGINAL.search(clause):
        return False
    for match in FAILURE.finditer(clause):
        word = match.group(0)
        if word in NEGATABLE and negated(clause, match.start()):
            continue
        if word in CONTENT_ERRORS:
            if EDIT_VERB.search(clause[: match.start()]):
                continue
            if not RUN_SUBJECT.search(clause):
                continue
        return True
    return False


def reports_failure_in(sentence):
    """True when a folded sentence has a clause that reports a failure."""
    return any(clause_failure(part) for part in clauses(unquoted(sentence)))


def reports_file_failure(sentence):
    """True when a clause of the sentence reports that a file or the save failed."""
    return any(
        clause_failure(part) and ABOUT_FILE.search(part) is not None
        for part in clauses(unquoted(sentence))
    )


def denies(sentence):
    """True when a folded sentence states that no file was made."""
    return DENIES_FILE.search(unquoted(sentence)) is not None


def affirmed(sentence):
    """A folded sentence without its failure clauses (joining words kept)."""
    pieces = re.split("(" + CLAUSE.pattern + ")", unquoted(sentence))
    kept = []
    for index in range(0, len(pieces), 2):
        if clause_failure(pieces[index]):
            continue
        if kept:
            kept.append(pieces[index - 1])
        kept.append(pieces[index])
    return "".join(kept)


def bare(sentence):
    """A folded sentence without quotes and leading symbols (emoji, bullets, bold)."""
    return LEADING_SYMBOLS.sub("", unquoted(sentence))


def claim_matches(sentence, inputs=frozenset()):
    """The claim phrases of a folded sentence that are not negated (empty: no claim).

    A clause reporting a failure claims nothing; the other clauses of the sentence still
    do. An offer to download the original, or only the user's inputs by name, is no claim
    of a new file.
    """
    sentence = bare(sentence)
    found = []
    parts = clauses(sentence)
    if parts and not clause_failure(parts[0]):
        opening = OPENING_CLAIM.match(LEADING_SYMBOLS.sub("", parts[0]))
        if opening:
            found.append(opening.group(0))
    for part in parts:
        if clause_failure(part):
            continue
        for match in CLAIM.finditer(part):
            if not negated(part, match.start()):
                found.append(match.group(0))
        offers = [
            m for m in DOWNLOAD_CLAIM.finditer(part) if not negated(part, m.start())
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


def strong_claim(sentence):
    """True when a folded sentence strongly claims a made file (STRONG_CLAIM)."""
    text = unquoted(sentence)
    if STRONG_CLAIM.search(text):
        return True
    return STRONG_DOWNLOAD.search(text) is not None and not WEB_SITE.search(text)


def made_names(sentence, suffixes=None, point=False):
    """File names a folded sentence makes: objects of a making (or pointing) verb.

    A name counts when it follows the verb in the same comma-free clause, with at most
    OBJECT_WORDS words and no source word between ("đã tạo X.docx và Y.xlsx" makes both,
    "đã tạo X từ Y.xlsx" makes only X). With ``point`` a pointing verb ("xem", "open") is a
    making verb too, for documents only.
    """
    text = unquoted(sentence)
    found = []
    for token_match in FILE_TOKEN.finditer(text):
        token = token_match.group(1).strip(".,;:!?")
        suffix = token.rsplit(".", 1)[-1]
        if suffixes is not None and suffix not in suffixes:
            continue
        head = OBJECT_CLAUSE.split(text[: token_match.start()])[-1]
        verbs = list(MAKE_VERB.finditer(head))
        if point and suffix in DOCUMENT_SUFFIXES:
            verbs += list(POINT_VERB.finditer(head))
        for verb in verbs:
            if negated(head, verb.start()):
                continue
            between = head[verb.end() :].split()
            if len(between) <= OBJECT_WORDS and not any(
                word.strip(".,()") in SOURCE_WORDS for word in between
            ):
                found.append(token)
                break
    return found


def unknown(tokens, known):
    """The tokens that match no known name (by folded suffix)."""
    return [
        token for token in tokens if not any(name.endswith(token) for name in known)
    ]


def file_claim(sentence, known, refused):
    """True when a claim sentence is about a file, not only "done" or an edit in general.

    It names a refused output or makes a file that is not known, strongly claims a made
    file, or puts a claim next to a file noun ("Đã lưu xong bản sao", "Tệp đã sẵn sàng").
    """
    matches = claim_matches(sentence, known)
    if not matches:
        return False
    text = affirmed(sentence)
    if any(named(text, name) for name in refused):
        return True
    if unknown(made_names(text, point=True), known) or strong_claim(text):
        return True
    strong = [m for m in matches if not COMPLETION.match(m)]
    return bool(strong) and FILE_NOUN.search(text) is not None


def named(text, name, outside=()):
    """True when the answer names ``name`` as a whole name (folded comparison).

    Occurrences inside one of the ``outside`` names (longer names the answer may write, such
    as stored host names) do not count.
    """
    target = fold_name(name)
    if not target:
        return False
    folded = fold_name(text)
    masks = {fold_name(other) for other in outside or () if isinstance(other, str)}
    masks = sorted((mask for mask in masks if mask and mask != target), key=len)
    for mask in reversed(masks):
        folded = folded.replace(mask, "\n")
    pattern = r"(?<![\w.-])" + re.escape(target) + r"(?![\w])"
    return re.search(pattern, folded) is not None


def reason_text(code, reason):
    """The Vietnamese words for one refusal."""
    if reason in REASON_TEXT:
        return REASON_TEXT[reason]
    return CODE_TEXT.get(code, "tệp không được giữ")


def describe(rejected):
    """'"a.pptx" (gói tệp có tên phần (part) bị trùng)' for at most MAX_NAMED refusals.

    Only the Vietnamese reason is shown; the finite codes stay in the event payload.
    """
    parts = []
    for name, code, reason in rejected[:MAX_NAMED]:
        parts.append(
            f"{json.dumps(name[:NAME_CHARS], ensure_ascii=False)} "
            f"({reason_text(code, reason)})"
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
            f"{NOTICE_HEAD} không có tệp nào được tạo trong lượt này. Chương trình không "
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


# ADR-222 §12.4, strict mode. Emphasis markers: "*", "~" and an "_" at a
# word edge ("bao_cao.docx" keeps its underscore).
EMPHASIS = re.compile(r"\*+|~+|(?<!\w)_+|_+(?!\w)")
BLOCK_START = re.compile(r"^\s*(?:[-*+]\s|\d+[.)]\s|#|>|\|)")
NAME_LINE = re.compile(
    r"^\s*(?:[-*+]\s+|\d+[.)]\s+)?[\"'“”‘’]?([^:!?\n]{1,200}?\.(?:"
    + "|".join(FILE_SUFFIXES)
    + r"))[\"'“”‘’]?\s*$",
    re.IGNORECASE,
)
# A claim that the user's own file changed: a file noun, at most three words, then "đã
# (được) lưu/cập nhật/sửa/ghi (lại)"; "đã lưu/cập nhật … vào tệp … của bạn/gốc"; English
# "(has been|was|is) updated/saved" after a file noun and "updated/saved your file".
USER_FILE_CLAIM = re.compile(
    r"\b(?:tep|file|bang tinh|tai lieu|workbook|document|spreadsheet|ban trinh chieu|"
    r"presentation|deck)\b(?: \S+){0,3}? da (?:duoc )?(?:luu(?! y\b)|cap nhat|sua|"
    r"chinh sua|ghi(?! nho| nhan| de))(?: lai)?\b"
    r"|\bda (?:duoc )?(?:luu(?! y\b)|cap nhat|ghi(?! nho| nhan| de))\b(?: \S+){0,6}? vao "
    r"(?:tep|file|bang tinh|tai lieu|workbook)\b(?: \S+){0,4}? (?:cua ban|goc)\b"
    r"|\b(?:file|workbook|document|spreadsheet|presentation|deck)\b(?: \S+){0,3}? "
    r"(?:has been|have been|was|were|is|are) (?:now |successfully )?(?:updated|saved|"
    r"modified|edited)\b"
    r"|\b(?:updated|saved|modified|edited) your (?:\w+ )?(?:file|workbook|document|"
    r"spreadsheet|presentation|deck)\b"
)
NOTICE_SPOOF = "(trích) "
# Markdown that may open a rendered line before its text: quotes, emphasis, headings,
# "-", "*" and "+" bullets, "1." and "2)" list items, and invisible characters.
SPOOF_LEAD = re.compile(
    r"^(?:[\s>*_#~`+\-\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]"
    r"|\d+[.)])*"
)
NOTICE_HEAD_FOLDED = "thong bao cua he thong"
# Folded openings of host-written lines a model line may not imitate: the notice head and
# the guarded answer's status block ("> Tệp mới: …", "> Lượt này không tạo tệp mới nào.").
# Words may also touch, as when a zero-width character stood for the space.
HOST_LINE_HEAD = re.compile(
    "|".join(
        " ?".join(phrase.split())
        for phrase in (NOTICE_HEAD_FOLDED, "tep moi :", "luot nay khong tao tep moi")
    )
)
# Line breaks as the web renderer reads them (markdown.js turns \r\n and a lone \r to \n).
RENDERED_BREAK = re.compile(r"(\r\n?|\n)")


def strict_text(answer):
    """The answer as strict mode reads it (ADR-222 §12.4).

    Code blocks go; an inline code span keeps only a file name (quotes dropped); emphasis
    markers go; a line ending in ":" joins a following line that is only a file name; the
    soft line breaks of a paragraph join, so a claim and its name read as one sentence.
    """
    text = FENCE.sub("\n", str(answer or ""))

    def inline(match):
        inner = match.group(1).strip().strip("\"'“”‘’")
        return inner if CODE_NAME.fullmatch(inner) else " "

    text = INLINE_CODE.sub(inline, text)
    text = EMPHASIS.sub("", text)
    lines = text.split("\n")
    merged = []
    index = 0
    while index < len(lines):
        line = lines[index]
        following = lines[index + 1] if index + 1 < len(lines) else None
        name = NAME_LINE.match(following) if following is not None else None
        if line.rstrip().endswith(":") and name is not None:
            merged.append(line.rstrip()[:-1].rstrip() + " " + name.group(1).strip())
            index += 2
            continue
        merged.append(line)
        index += 1
    joined = []
    for line in merged:
        if (
            joined
            and joined[-1].strip()
            and line.strip()
            and not BLOCK_START.match(line)
            and not TABLE_ROW.match(joined[-1])
        ):
            joined[-1] = joined[-1].rstrip() + " " + line.strip()
        else:
            joined.append(line)
    return "\n".join(joined)


def user_file_claim(sentence):
    """True when a folded sentence says the user's file was saved or updated (strict).

    Failure clauses, negated claims and sentences about an earlier turn are exempt.
    """
    text = unquoted(sentence)
    if EARLIER.search(text):
        return False
    for part in clauses(text):
        if clause_failure(part):
            continue
        for match in USER_FILE_CLAIM.finditer(part):
            if not negated(part, match.start()):
                return True
    return False


def visible(line):
    """The line without format characters (zero-width, bidi, soft hyphen)."""
    return "".join(char for char in line if unicodedata.category(char) != "Cf")


def neutralise_notice_lines(text):
    """Prefix ``(trích) `` to every model line that opens like a host line (§12.3).

    Host lines are the notice head and the status block. Lines split at every break the web
    renders (LF, CRLF and a lone CR) and keep their own breaks. The host's notice and status
    block are appended afterwards, so only a forged one is quoted.
    """
    parts = RENDERED_BREAK.split(str(text or ""))
    for index in range(0, len(parts), 2):
        if HOST_LINE_HEAD.match(fold(SPOOF_LEAD.sub("", visible(parts[index])))):
            parts[index] = NOTICE_SPOOF + parts[index]
    return "".join(parts)


def file_claim_notice(answer, files, strict=False):
    """Return a FileClaimNotice when the answer claims a file the turn did not store, else None.

    Rules (only on a turn that ran code.run), on the answer's prose (code blocks, inline
    code other than a file name, and table rows are left out). A sentence that states no
    file was made (DENIES_FILE) is no claim, but it never covers another sentence:
    - ``claim_without_file``: nothing was stored and, with outputs refused, a sentence
      affirms making, saving or editing (when the answer also denies a file or reports that
      a file failed, only a claim about a file counts, not a bare "Done"); with no output at
      all, a sentence strongly claims a made file (``strong_claim``) or makes (``made_names``)
      a file that is neither an input nor known to the conversation;
    - ``named_rejected_only``: nothing was stored and the answer names a refused output;
    - ``named_not_stored``: something was stored, but the answer names a refused output that
      was never stored, or a claim sentence about this turn makes a document of a stored or
      refused type (or docx, xlsx, pptx, pdf) that is neither stored, an input nor known.

    ``strict`` (ADR-222 §12.4) reads ``strict_text`` and, when nothing was
    stored, also counts a claim that the user's file was saved or updated
    (``user_file_claim``) as ``claim_without_file``.
    """
    if not files.ran or not isinstance(answer, str) or not answer.strip():
        return None
    if strict:
        answer = strict_text(answer)
    parts = sentences(answer)
    text = "\n".join(parts)
    stored = {fold_name(name) for name in files.stored}
    known = frozenset(fold_name(name) for name in (*files.inputs, *files.known))
    refused = [name for name, _, _ in files.rejected]
    rule = None
    if not files.stored:
        candidates = [
            part
            for part in parts
            if not denies(part) or any(named(part, name) for name in refused)
        ]
        claimed = [part for part in candidates if claims(part, known)]
        honest = any(denies(part) or reports_file_failure(part) for part in parts)
        if files.rejected and any(
            not honest or file_claim(part, known, refused) for part in claimed
        ):
            rule = "claim_without_file"
        elif any(
            not EARLIER.search(part)
            and (
                strong_claim(affirmed(part))
                or unknown(made_names(affirmed(part), point=True), known | stored)
            )
            for part in claimed
        ):
            rule = "claim_without_file"
        elif any(
            named(text, name) and not reports_failure(parts, name) for name in refused
        ):
            rule = "named_rejected_only"
        elif strict and any(user_file_claim(part) for part in parts):
            rule = "claim_without_file"
    else:
        refused_only = [name for name in refused if fold_name(name) not in stored]
        if any(
            named(text, name) and not reports_failure(parts, name)
            for name in refused_only
        ):
            rule = "named_not_stored"
        else:
            every = stored | known | {fold_name(name) for name in refused}
            suffixes = {name.rsplit(".", 1)[-1] for name in every if "." in name}
            suffixes |= set(DOCUMENT_SUFFIXES)
            if any(
                unknown(made_names(affirmed(part), suffixes), every)
                for part in parts
                if not EARLIER.search(part) and claims(part, known)
            ):
                rule = "named_not_stored"
    if rule is None:
        return None
    return FileClaimNotice(rule, notice_text(rule, files), files.rejected, files.stored)


# A chart the answer says was drawn: the making verb and the chart in one clause, either way
# round, or the chart shown "below".
CHART_CLAIM = re.compile(
    r"\b(?:da|vua) (?:duoc )?(?:ve|tao|lap|dung|xuat(?! hien)|hoan thanh|hoan tat)"
    r"(?: \S+){0,4}? (?:bieu do|do thi|chart|graph)\b"
    r"|\b(?:bieu do|do thi)\b(?: \S+){0,6}? (?:(?:da|vua) (?:duoc )?(?:ve|tao|lap|dung|"
    r"xuat(?! hien)|hoan thanh|san sang)|(?:o |ngay )?(?:ben |phia )?duoi(?: day)?)\b"
    r"|\bday la (?:\S+ ){0,2}?(?:bieu do|do thi)\b"
    r"|\b(?:drew|drawn|plotted|created|generated|made)(?: \S+){0,4}? (?:chart|graph|plot)\b"
    r"|\b(?:chart|graph|plot)\b(?: \S+){0,4}? (?:has been|was|is) (?:drawn|created|"
    r"generated|ready|below)\b"
    r"|\bhere(?: is|'s) (?:the |your |a )?(?:\S+ )?(?:chart|graph|plot)\b"
)
# A longer sentence says the same with the chart, "đã" or "xong" and the making verb further
# apart: "Biểu đồ … đã được vẽ xong", "Mình vẽ xong biểu đồ rồi", "đã phân tích … và vẽ biểu đồ".
CHART_NOUN = re.compile(r"\b(?:bieu do|do thi|chart|graph|plot)\b")
CHART_MADE = re.compile(
    r"\b(?:ve|tao|lap|dung|xuat(?! hien)|chen|them|luu(?! y)|hoan thanh|hoan tat|hoan thien|"
    r"trinh bay|gui)\b"
)
CHART_DONE = re.compile(r"\b(?:da|vua)\b(?! (?:co the|muon|yeu cau|nho|hoi|noi)\b)")
CHART_DONE_AFTER = re.compile(r"^ ?(?:\S+ ){0,2}?(?:xong|thanh cong|hoan tat)\b")
# "bạn có thể vẽ biểu đồ", "đủ để vẽ biểu đồ": an offer or a purpose, nothing done.
CHART_OPEN = re.compile(
    r"\b(?:co the|hay|muon|se|nen|can|de|neu|cach|bang cach|yeu cau)(?: \S+)?$"
)
CHART_TEXT = (
    f"{NOTICE_HEAD} lượt này không có hình biểu đồ nào được tạo. Bạn có thể yêu cầu Aevra "
    "vẽ lại."
)


CHART_FAILED_TEXT = (
    f"{NOTICE_HEAD} chương trình vẽ của lượt này bị lỗi nên chưa có hình biểu đồ nào. Bạn có "
    "thể yêu cầu Aevra vẽ lại."
)
FAILURE_SAID = re.compile(
    r"\b(?:chưa|không)(?: thể)?(?: \w+){0,2} (?:vẽ|tạo|lưu|hiển thị|có (?:hình|ảnh|biểu đồ))"
    r"|\blỗi\b|thất bại|could not|couldn['’]t|can(?:no|['’])t|unable|failed|\berror\b",
    re.IGNORECASE,
)


def chart_failed_notice(answer):
    """The host notice for an answer that keeps silent about a chart whose program failed.

    "Tôi sẽ vẽ biểu đồ với dữ liệu này" was the whole answer, and no picture came (live
    2026-12-31).
    """
    text = unicodedata.normalize("NFC", answer)
    if FAILURE_SAID.search(text):
        return None
    return FileClaimNotice("chart_failed", CHART_FAILED_TEXT)


def says_chart_made(sentence):
    """True when a sentence tells that a chart is made, wherever its words stand."""
    if sentence.endswith("?") or CHART_NOUN.search(sentence) is None:
        return False
    for match in CHART_MADE.finditer(sentence):
        before = sentence[: match.start()].rstrip()
        if negated(sentence, match.start()) or CHART_OPEN.search(before):
            continue
        if CHART_DONE.search(before) or CHART_DONE_AFTER.match(sentence[match.end() :]):
            return True
    return False


def chart_claim_notice(answer):
    """The host notice when the answer says that a chart was drawn, else None.

    Only for a turn whose request was a chart and which stored no file at all.
    """
    for part in sentences(strict_text(answer)):
        text = unquoted(part)
        if EARLIER.search(text):
            continue
        for clause in clauses(text):
            match = CHART_CLAIM.search(clause)
            if (
                match is not None
                and not clause_failure(clause)
                and not negated(clause, match.start())
            ):
                return FileClaimNotice("chart_not_made", CHART_TEXT)
        if says_chart_made(affirmed(part)):
            return FileClaimNotice("chart_not_made", CHART_TEXT)
    return None


def claims_name(sentence, name):
    """True when a clause of the sentence that reports no failure names ``name`` and
    affirms making it."""
    target = fold_name(name)
    return any(
        not clause_failure(part) and target in fold_name(part) and claims(part)
        for part in clauses(bare(sentence))
    )


def reports_failure(parts, name):
    """True when every sentence naming ``name`` reports a failure or denies a file, and
    none of them also affirms making it in a clause that names it."""
    target = fold_name(name)
    if isinstance(parts, str):
        parts = sentences(parts)
    mentions = [part for part in parts if target in fold_name(part)]
    return bool(mentions) and all(
        (reports_failure_in(part) or denies(part)) and not claims_name(part, name)
        for part in mentions
    )


def append_notice(answer, notice):
    """The answer followed by the host notice as its own paragraph."""
    body = (answer or "").rstrip()
    return f"{body}\n\n> {notice.text}" if body else notice.text
