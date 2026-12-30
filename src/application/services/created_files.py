"""Which files the assistant created an edit request means (ADR-222 §14).

An upload is mounted on every later turn. A file the assistant made is mounted only when the
user's own latest message asks to change it, so an ordinary question after a created file
keeps the turn it had. Only message text and stored names are read, never file or tool text.

Pure functions: no store, no logging, no I/O.
"""

from __future__ import annotations

import re
import unicodedata

from src.application.services.file_claim_guard import fold
from src.application.services.file_edit_intent import QUOTED_SPAN, asks_edit
from src.application.services.file_turn_answer import ANSWER_CLAUSE, DONE_CLAIM
from src.application.services.file_turn_route import wants_edit
from src.application.services.output_naming import HOST_LABEL, split_suffix

# A shorter stem ("a.docx") names a file only together with its suffix.
STEM_CHARS = 4
# Words for a file itself, matched on folded text.
FILE_WORDS = re.compile(
    r"\b(?:file|tep|word|excel|powerpoint|docx|xlsx|pptx|slide|sheet|van ban|tai lieu|"
    r"bang tinh|document|spreadsheet|presentation)\b"
)
# Words for a part of a file. They mean the created file only right after the answer that
# gave it. Accented text is matched accented: "có" is not "cỡ", "từ" is not "tủ".
PART_WORDS = (
    r"câu(?! hỏi| chuyện| trả lời)|dòng|hàng|cột|ô|mục|đoạn|phần|trang|bảng|tiêu đề|"
    r"chữ|nội dung|điều|khoản|cuối|đầu|thành"
)
PART = re.compile(
    rf"\b(?:{PART_WORDS}|row|column|cell|title|heading|paragraph|section)\b"
)
PART_PLAIN = re.compile(
    rf"\b(?:{fold(PART_WORDS)}|row|column|cell|title|heading|paragraph|section)\b"
)
# "chuyển file word đó sang pdf" asks for another format, which no edit can give.
CONVERTS = re.compile(
    r"\b(?:chuyen|doi|convert|xuat|export)\b[^.\n]*\b(?:sang|thanh|ra|to|as|into)\s+"
    r"(?:(?:file|tep|dang|dinh dang|a|an)\s+)*"
    r"(?:pdf|word|excel|powerpoint|docx|xlsx|pptx|csv|markdown|md|html|txt)\b"
)
# The user means the first version, not the newest one.
FIRST_VERSION = re.compile(r"\b(?:goc|ban dau|ban cu|original)\b")
ANSWER_FILE = re.compile(
    r"\b(?:tep|file|van ban|tai lieu)\b|\.(?:docx|xlsx|pptx)\b", re.IGNORECASE
)
# An Office file name as an answer shows it: quoted, bold or in a code span.
SHOWN_NAME = re.compile(
    r"[\"“`*]([^\"“”`*\r\n]{1,180}\.(?:docx|xlsx|pptx))(?=[\"”`*])", re.IGNORECASE
)
POINTS_AT_FILE = re.compile(
    r"^(?:(?:(?:trong|cua|theo)\s+)?(?:tep|file|tai lieu|van ban|(?:dieu|muc|phan)\s+\d+)"
    r"[\s,:]+)+"
)
FILE_NAME = re.compile(r"[^\r\n]{1,180}\.(?:docx|xlsx|pptx)", re.IGNORECASE)
OFFERS_FILE = re.compile(r"\b(?:tai|the ben duoi|download)\b")
# The host's own status line of an earlier turn, which a model may copy.
STATUS_COPY = re.compile(r"^\W*(?:trich\W+)?tep moi: *[`\"]")
# "Bạn muốn sửa tệp nào?", "tôi cần biết tên của tệp": the answer asks for the file itself.
WHICH_FILE = re.compile(
    r"\b(?:tep|file)\b(?: \S+){0,3}? (?:nao|gi)\b|\bten (?:\S+ ){0,2}?(?:tep|file)\b|"
    r"\b(?:which|what) file\b|\b(?:dinh kem|gui|tai) (?:\S+ ){0,3}?(?:tep|file)\b"
)
PLAIN_NOTE = (
    "[Host] Lượt này không tạo và không sửa tệp nào. Trả lời thẳng câu hỏi ngay trong khung "
    "chat; không nói đã thêm vào tệp hay có tệp để tải."
)
NO_NEW_FILE_ANSWER = (
    "Lượt này không có tệp nào được tạo hay sửa. Bạn hãy hỏi lại, và nói rõ nếu muốn đưa nội "
    "dung vào tệp."
)
NO_FILE_ANSWER = (
    "Lượt này tôi chưa sửa được tệp nào và không có tệp mới, vì không mở được tệp bạn muốn "
    "sửa trong cuộc trò chuyện này. Hãy đính kèm tệp đó rồi gửi lại yêu cầu."
)


def folded(text):
    """``fold`` of any value, with one space between words."""
    return " ".join(fold(str(text or "")).split())


def names_file(text, name):
    """True when ``text`` holds the file's full name, or its stem when long enough."""
    place = folded(text)
    if name and folded(name) in place:
        return True
    stem = folded(split_suffix(name)[0])
    return len(stem) >= STEM_CHARS and (
        re.search(rf"(?<!\w){re.escape(stem)}(?!\w)", place) is not None
    )


def names_part(text):
    """True when the request names a part of a file, or quotes the text to change."""
    if QUOTED_SPAN.search(text):
        return True
    typed = " ".join(unicodedata.normalize("NFC", text).lower().split())
    return (PART_PLAIN if fold(typed) == typed else PART).search(typed) is not None


def asks_created_edit(text, names, previous="", creating=False) -> bool:
    """True when ``text`` asks to edit one of the created files ``names``.

    ``previous`` is the assistant's last answer and ``creating`` whether the message asks for
    a new file, which only a named created file overrides.
    """
    if not isinstance(text, str) or not names or not wants_edit(text):
        return False
    if CONVERTS.search(folded(text)):
        return False
    if any(names_file(text, name) for name in names):
        return True
    if creating:
        return False
    if FILE_WORDS.search(folded(QUOTED_SPAN.sub(" ", text))):
        return True
    return names_part(text) and any(names_file(previous, name) for name in names)


def version_key(name):
    """What the versions of one file share: its stem without the host's label, and suffix."""
    stem, suffix = split_suffix(unicodedata.normalize("NFC", str(name)))
    return folded(HOST_LABEL.sub("", stem)), suffix


def newest_versions(rows, text):
    """``rows`` of (id, kind, name), newest first, without the versions a later one replaced.

    An older version stays when the request writes its full name or asks for the first one.
    """
    kept, versions, names = [], set(), set()
    first = FIRST_VERSION.search(folded(text)) is not None
    for row in rows:
        name, key = folded(row[2]), version_key(row[2])
        if name in names or (
            key in versions and not first and name not in folded(text)
        ):
            continue
        names.add(name)
        versions.add(key)
        kept.append(row)
    return kept


def claims_file_edit(request, answer) -> bool:
    """True when a file edit was asked and a clause of the answer says a file was changed."""
    if not asks_edit(request) or not ANSWER_FILE.search(folded(request)):
        return False
    return any(
        DONE_CLAIM.search(" ".join(re.findall(r"\w+", folded(clause))))
        and ANSWER_FILE.search(folded(clause))
        for clause in ANSWER_CLAUSE.split(str(answer or "").replace("*", ""))
    )


def is_status_copy(line) -> bool:
    """True for a line that reads like the host's status line for a stored file."""
    return STATUS_COPY.search(folded(line)) is not None


def names_known_file(shown, texts) -> bool:
    """Whether shown words are the name of a file, as in "**tệp Hop dong.docx**"."""
    shown = POINTS_AT_FILE.sub("", shown)
    return any(
        isinstance(text, str) and FILE_NAME.fullmatch(text) and shown == folded(text)
        for text in texts
    )


def offers_unknown_file(answer, texts) -> bool:
    """True when the answer offers a file that no message of the conversation names.

    Read only on a turn that stored no file: a copied status line, or a new Office name in a
    clause that says it was made or can be downloaded, is then never true.
    """
    known = folded(" ".join(text for text in texts if isinstance(text, str)))
    known = f"{known} {known.replace(chr(92), '')}"
    for line in str(answer or "").splitlines():
        if is_status_copy(line):
            return True
        for clause in ANSWER_CLAUSE.split(line):
            words = " ".join(re.findall(r"\w+", folded(clause)))
            if not (DONE_CLAIM.search(words) or OFFERS_FILE.search(words)):
                continue
            if any(
                name not in known and not names_known_file(name, texts)
                for name in map(folded, SHOWN_NAME.findall(clause.replace("\\", "")))
            ):
                return True
    return False


def asks_which_file(answer) -> bool:
    """True when an answer asks the user which file to edit, or to send it."""
    return "?" in str(answer or "") and WHICH_FILE.search(fold(answer)) is not None


def plain_messages(messages):
    """The conversation to ask once more: no copied status line, and the host's note."""
    plain = []
    for item in messages:
        content = item["content"]
        if item["role"] == "assistant":
            lines = [x for x in content.splitlines() if not is_status_copy(x)]
            content = "\n".join(lines).strip() or "Đã xong."
        plain.append({**item, "content": content})
    plain[-1]["content"] += f"\n\n{PLAIN_NOTE}"
    return plain
