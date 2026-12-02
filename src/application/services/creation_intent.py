"""Detect, on the host, which kinds of new artifact the user's own message asks to create.

The O2 agent offers an effect-A creation tool only when the current user message asks for that
kind of file or an image. Measured on 2026-12-03: offering creation tools on every turn made the
model create unrequested files after reading (148 unrequested calls in 460 cases). This only
narrows the catalog; the model still decides whether to call the tool.
"""

from __future__ import annotations

import re
import unicodedata

LETTER = r"[^\W_]"
# Verbs that ask for a new artifact. "ghi đè" (overwrite), "sửa" (edit) are deliberately absent.
CREATE_VERB = (
    r"tạo|soạn|viết|xuất|lập|làm|chuẩn bị|create|make|produce|generate|write|export|build|"
    r"draft|prepare|give me"
)
DOCUMENT_KINDS = {
    "doc.create_docx": r"word|docx|\.docx",
    "sheet.create_xlsx": r"excel|xlsx|\.xlsx|bảng tính|spreadsheet|workbook",
    "file.create_md": r"markdown|\.md|tệp md|file md",
    "file.create_csv": r"csv|\.csv",
}
# Words that may stand between a verb and the image it creates.
FILLER = (
    r"một|1|cái|bức|tấm|vài|mấy|những|các|cho|tôi|mình|em|giúp|hộ|giùm|dùm|"
    r"a|an|the|some|me|us|one|new|simple|small|beautiful|đẹp"
)
IMAGE_TARGET = (
    r"hình ảnh|hình minh họa|ảnh(?! hưởng)|bức tranh|tranh(?! luận| chấp| cãi| thủ| cử| giành)|"
    r"image|picture|illustration|painting|photo|drawing|artwork|logo"
)
DRAW_VERB = r"vẽ|draw|paint|sketch|illustrate"
# A drawing of these is a document or chart task, not an image.
NOT_IMAGE = r"biểu đồ|đồ thị|sơ đồ|lưu đồ|bảng|chart|graph|diagram|plot|table|flowchart"
WINDOW = 60


def _word(pattern):
    return rf"(?<!{LETTER})(?:{pattern})(?!{LETTER})"


_VERB = re.compile(_word(CREATE_VERB), re.IGNORECASE)
_KINDS = {
    name: re.compile(_word(pattern), re.IGNORECASE)
    for name, pattern in DOCUMENT_KINDS.items()
}
# Up to three describing words may precede the image noun ("a watercolor landscape painting"),
# but never a document word: "tạo file Word có hình ảnh" asks for a document, not an image.
DOCUMENT_WORDS = (
    r"file|tệp|word|docx|excel|xlsx|csv|markdown|tài liệu|văn bản|báo cáo|slide|bảng|"
    r"document|report|presentation|spreadsheet|table|sheet|with|có|kèm|gồm"
)
_CREATE_IMAGE = re.compile(
    _word(CREATE_VERB)
    + rf"(?:\s+(?:{FILLER})(?!{LETTER})){{0,4}}"
    + rf"(?:\s+(?!(?:{DOCUMENT_WORDS})(?!{LETTER})){LETTER}+){{0,3}}\s+"
    + _word(IMAGE_TARGET),
    re.IGNORECASE,
)
_DRAW = re.compile(_word(DRAW_VERB), re.IGNORECASE)
_NOT_IMAGE = re.compile(_word(NOT_IMAGE), re.IGNORECASE)


def _normalize(text):
    return unicodedata.normalize("NFC", text).lower()


def creation_intent(text):
    """Return the registry creation tool names the message asks for; empty when none."""
    if not isinstance(text, str) or not text.strip():
        return frozenset()
    found = set()
    for line in _normalize(text).splitlines():
        verbs = [match.end() for match in _VERB.finditer(line)]
        for name, pattern in _KINDS.items():
            for match in pattern.finditer(line):
                # A create verb must come before the file kind, close to it.
                if any(0 <= match.start() - end <= WINDOW for end in verbs):
                    found.add(name)
                    break
        if _CREATE_IMAGE.search(line):
            found.add("image.generate")
        for match in _DRAW.finditer(line):
            following = line[match.end() : match.end() + 30]
            if not _NOT_IMAGE.search(following):
                found.add("image.generate")
                break
    return frozenset(found)
