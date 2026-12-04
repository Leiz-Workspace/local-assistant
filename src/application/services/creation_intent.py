"""Detect, on the host, which kinds of new artifact the user's own message asks to create.

The O2 agent offers an effect-A creation tool only when the current user message asks for that
kind of file or an image. Measured on 2026-12-03: offering creation tools on every turn made the
model create unrequested files after reading (148 unrequested calls in 460 cases). This only
narrows the catalog; the model still decides whether to call the tool.

A short affirmative reply ("Có, làm đi", "Yes please") asks for whatever the previous assistant
turn offered to create, so the caller may pass that turn as ``previous``. Anything ambiguous asks
for nothing: a missed request costs one rephrase, an unrequested file is what this guards against.
"""

from __future__ import annotations

import re
import unicodedata

LETTER = r"[^\W_]"
# Verbs that ask for a new artifact. "ghi đè" (overwrite), "sửa" (edit) are deliberately absent.
# "làm" is not a request in "làm ơn" (please), "làm sao/gì/thế nào" (how/what) or "làm cho ảnh…"
# (make the photo …); "lưu ý" means "note".
LAM = r"làm(?!\s+(?:ơn|sao|gì|thế|như|cách|vậy|được|việc|ra sao|cho(?!\s+(?:tôi|mình|em|tớ|anh|chị))))"
CREATE_VERB = (
    rf"tạo|soạn|viết|xuất|lập|{LAM}|chuẩn bị|lưu(?!\s+ý)|ghi ra|ghi vào|đưa vào|"
    r"create|make|produce|generate|write|export|build|draft|prepare|give me|save|put"
)
# Conversion verbs ask for the kind they convert to: "chuyển … sang Word", "convert … to markdown".
CONVERT_VERB = r"chuyển|đổi|biến|convert|turn"
CONVERT_TARGET = (
    r"(?:sang|thành|qua|into|to|as)\s+"
    r"(?:(?:một|1|file|tệp|định dạng|dạng|format|a|an|the)\s+)*$"
)
# Wanting verbs ask for the kind only when it is their direct object ("cần một file Word").
WANT_VERB = r"cho (?:tôi|mình|em|tớ|anh|chị)|xin|cần|muốn|need|want|would like|i'd like"
OBJECT_WORDS = frozenset(
    "một 1 cái bản file tệp các những vài mấy thêm xin dạng định kiểu ra thành sang cho tôi "
    "mình em giúp hộ nhé mới nhỏ a an the one new some me us as in into to simple small".split()
)
DOCUMENT_KINDS = {
    "doc.create_docx": r"word|docx",
    "sheet.create_xlsx": r"excel|xlsx|bảng tính|spreadsheet|workbook",
    # A file name ends in ".md" right after a letter, so the dot is a lookbehind, not a boundary.
    "file.create_md": r"markdown|(?<=\.)md|tệp md|file md|dạng md",
    "file.create_csv": r"csv",
}
# Between the verb and the kind these words mean the file is read or explained, not created:
# "Viết giải thích về file Word", "Write a review of …".
READ_WORDS = (
    r"đọc|giải thích|phân tích|dịch|nhận xét|caption|mô tả|read|explain|analy[sz]e|analysis|"
    r"translate|review|describe|description"
)
# A kind right after "of / về / từ / for …" is what the text is about, not the output:
# "Write a summary of the Word document", "Viết tóm tắt cho file Word".
SUBJECT_END = (
    r"(?<!" + LETTER + r")(?:of|của|về|từ|from|about|cho|for)\s+"
    r"(?:(?:the|a|an|this|that|file|tệp|tài liệu|document|các|những)\s+)*$"
)
# Anywhere before the kind, these make it a programming question ("Write a SQL query to export
# CSV", "Viết công thức Excel"): code may or may not be wanted, so no file tool is offered.
CODE_WORDS = (
    r"code|script|query|truy vấn|sql|mysql|postgres|python|javascript|typescript|regex|pandas|"
    r"vba|bash|shell|lệnh|command|chương trình|program|function|hàm|macro|công thức|formula"
)
# An existing file: "file Excel này", "the attached Word document", "this spreadsheet".
EXISTING_BEFORE = (
    r"(?:đính kèm|attached|this|that|these|those|existing|uploaded|my|your)\s+"
    r"(?:(?:file|tệp|document|tài liệu)\s+)?$"
)
EXISTING_AFTER = (
    r"^\s*(?:(?:file|tệp|document|doc|sheet|workbook|spreadsheet|tài liệu|văn bản)\s+)?"
    r"(?:này|kia|đó|ấy|đính kèm|đã đính kèm|đã gửi|vừa gửi|ở trên|bên trên|của tôi|của mình|"
    r"attached|above|uploaded|i sent|you sent)(?!" + LETTER + ")"
)
# A how-to question asks for instructions, not a file: "Làm thế nào để export CSV", "how to make".
HOW_TO = (
    r"(?:làm thế nào|làm sao|như thế nào|thế nào|bằng cách nào|cách nào|cách|hướng dẫn|"
    r"how\s+(?:do|can|could|should|would|to)|how's|is it possible)"
    r"(?:\s+\S+){0,3}\s*$"
)
# A negated verb asks for nothing: "Đừng tạo file Word", "tôi không muốn vẽ", "Don't create".
NEGATION = (
    r"(?:đừng|không|chẳng|chưa|khỏi|ko|don't|dont|do not|doesn't|didn't|can't|cannot|can not|"
    r"won't|shouldn't|no need to|not|never)"
    r"(?:\s+(?:cần|muốn|phải|nên|được|hãy|có|thể|ai|bạn|mình|tôi|em|need to|want to|have to|to|"
    r"you|me|bother|i|we))*\s+$"
)
# Between a real request verb and a file kind, a negation or exclusion that reaches the kind
# declines it: "Tạo file Excel, không cần Word", "Create a CSV, not a Word file", "Xuất Excel
# thay vì Word". Only object words may follow it, so "Viết báo cáo không quá 2 trang ra file
# Word" still asks for Word.
GAP_NEGATION = (
    r"(?:đừng|không|chẳng|chưa|khỏi|ko|ngoại trừ|trừ|thay vì|thay cho|"
    r"don't|dont|do not|not|no|never|without|except|excluding|rather than|instead of|"
    r"other than)"
    r"(?:\s+(?:cần|muốn|phải|nên|được|có|làm|tạo|xuất|dùng|lấy|một|1|cái|bản|file|tệp|dạng|"
    r"định dạng|kiểu|ra|thêm|need|want|a|an|the|any|as|in|into|to|create|make|export|use|"
    r"file|format|bother|with))*\s+$"
)
# Words that may stand between a verb and the image it creates.
FILLER = (
    r"một|1|cái|bức|tấm|vài|mấy|những|các|cho|tôi|mình|em|giúp|hộ|giùm|dùm|"
    r"a|an|the|some|me|us|one|new|simple|small|beautiful|đẹp"
)
IMAGE_TARGET = (
    r"hình ảnh|hình minh họa|ảnh(?! hưởng)|bức tranh|tranh(?! luận| chấp| cãi| thủ| cử| giành)|"
    r"image|picture|illustration|painting|photo|drawing|artwork|logo"
)
# "hình" alone is an image only right after the verb: "tạo hình con mèo", not "tạo file có hình".
BARE_HINH = r"hình(?!\s+(?:thức|như|dạng|học|tượng|ảnh hưởng|nền tảng))"
# Writing or exporting is never how a picture is made: "Write a caption for this photo".
IMAGE_VERB = rf"tạo|{LAM}|create|make|produce|generate|render|design|thiết kế"
IMAGE_WANT = rf"{WANT_VERB}|give me"
DRAW_VERB = r"vẽ|draw|paint|sketch|illustrate"
# A drawing of these is a document or chart task, not an image.
NOT_IMAGE = r"biểu đồ|đồ thị|sơ đồ|lưu đồ|bảng|chart|graph|diagram|plot|table|flowchart"
WINDOW = 60
# Up to three describing words may precede the image noun ("a watercolor landscape painting"),
# but never a document word ("tạo file Word có hình ảnh" asks for a document) and never a word that
# makes the picture an existing one or the subject of something else ("caption cho ảnh này").
DOCUMENT_WORDS = (
    r"file|tệp|word|docx|excel|xlsx|csv|markdown|tài liệu|văn bản|báo cáo|slide|bảng|"
    r"document|report|presentation|spreadsheet|table|sheet|with|có|kèm|gồm|"
    r"caption|chú thích|mô tả|tiêu đề|prompt|alt|của|of|về|about|từ|from|trong|in|on|for|"
    r"this|that|these|those|my|your|này|đó|kia|xem|see|view|tìm|find|search|gửi|send|mở|open|"
    r"sửa|edit|chỉnh|đọc|read|tải|download|upload"
)
EXISTING_IMAGE = (
    r"^\s*(?:này|đó|kia|ấy|đính kèm|đã gửi|vừa gửi|ở trên|bên trên|của tôi|của mình|của bạn|"
    r"attached|above)(?!" + LETTER + ")"
)
# A short reply that only agrees: every word must be one of these, with at least one that agrees.
AGREE_WORDS = frozenset(
    "có ừ ừm ừa ờ uh ok okay oke okie được đc đồng ý vâng dạ yes yeah yep sure please go ahead "
    "do it chắc chắn tất nhiên of course".split()
)
REPLY_WORDS = AGREE_WORDS | frozenset(
    "làm tạo xuất vẽ đi nhé nha nhá luôn giúp mình tôi em với bạn rồi ngay chứ ạ à a cho "
    "đó vậy thế lại that one".split()
)
REPLY_MAX_WORDS = 8
# A previous assistant sentence that offers to create something, not one that reports it done.
OFFER = (
    r"có muốn|muốn (?:mình|tôi|em)|cần (?:mình|tôi|em)|(?:mình|tôi|em) có thể|để (?:mình|tôi|em)|"
    r"(?:mình|tôi|em) (?:sẽ )?(?:tạo|xuất|vẽ|làm|lập|soạn) .*(?:nhé|không|chứ)|"
    r"shall i|should i|do you want|would you like|want me to|i can(?!'t| not|not)|can i|let me know if"
)
OFFER_CHARS = 2000


def _word(pattern):
    return rf"(?<!{LETTER})(?:{pattern})(?!{LETTER})"


_CREATE = re.compile(_word(CREATE_VERB), re.IGNORECASE)
_CONVERT = re.compile(_word(CONVERT_VERB), re.IGNORECASE)
_WANT = re.compile(_word(WANT_VERB), re.IGNORECASE)
_CONVERT_TARGET = re.compile(CONVERT_TARGET, re.IGNORECASE)
_KINDS = {
    name: re.compile(_word(pattern), re.IGNORECASE)
    for name, pattern in DOCUMENT_KINDS.items()
}
_READ = re.compile(_word(READ_WORDS), re.IGNORECASE)
_SUBJECT_END = re.compile(SUBJECT_END, re.IGNORECASE)
_CODE = re.compile(_word(CODE_WORDS), re.IGNORECASE)
_EXISTING_BEFORE = re.compile(rf"(?<!{LETTER}){EXISTING_BEFORE}", re.IGNORECASE)
_EXISTING_AFTER = re.compile(EXISTING_AFTER, re.IGNORECASE)
_HOW_TO = re.compile(rf"(?<!{LETTER}){HOW_TO}", re.IGNORECASE)
_NEGATION = re.compile(rf"(?<!{LETTER}){NEGATION}", re.IGNORECASE)
_GAP_NEGATION = re.compile(rf"(?<!{LETTER}){GAP_NEGATION}", re.IGNORECASE)
_FILLERS = rf"(?:\s+(?:{FILLER})(?!{LETTER})){{0,4}}"
_CREATE_IMAGE = re.compile(
    _word(IMAGE_VERB)
    + _FILLERS
    + rf"(?:\s+(?!(?:{DOCUMENT_WORDS})(?!{LETTER})){LETTER}+){{0,3}}\s+"
    + _word(IMAGE_TARGET),
    re.IGNORECASE,
)
_WANT_IMAGE = re.compile(
    _word(IMAGE_WANT) + _FILLERS + r"\s+" + _word(IMAGE_TARGET), re.IGNORECASE
)
_CREATE_HINH = re.compile(
    _word(rf"{IMAGE_VERB}|{IMAGE_WANT}") + _FILLERS + r"\s+" + _word(BARE_HINH),
    re.IGNORECASE,
)
_EXISTING_IMAGE = re.compile(EXISTING_IMAGE, re.IGNORECASE)
_DRAW = re.compile(_word(DRAW_VERB), re.IGNORECASE)
_NOT_IMAGE = re.compile(_word(NOT_IMAGE), re.IGNORECASE)
_OFFER = re.compile(_word(OFFER), re.IGNORECASE)
_SENTENCE = re.compile(r"[^.!?\n]+[.!?]*")


def _normalize(text):
    text = unicodedata.normalize("NFC", text).lower()
    return text.replace("’", "'").replace("‘", "'")


def _requested(before):
    """Whether a verb whose line starts with ``before`` is a request, not negated or a how-to."""
    return not (_NEGATION.search(before) or _HOW_TO.search(before))


def _existing(line, start, end):
    """Whether the kind at line[start:end] names a file that already exists."""
    return bool(
        _EXISTING_BEFORE.search(line[:start]) or _EXISTING_AFTER.match(line[end:])
    )


def _object_gap(gap):
    words = gap.split()
    return len(words) <= 5 and all(word in OBJECT_WORDS for word in words)


def _document_kinds(line):
    verbs = (
        [(match, "create") for match in _CREATE.finditer(line)]
        + [(match, "convert") for match in _CONVERT.finditer(line)]
        + [(match, "want") for match in _WANT.finditer(line)]
    )
    verbs = [(m, kind) for m, kind in verbs if _requested(line[: m.start()])]
    found = set()
    for name, pattern in _KINDS.items():
        for match in pattern.finditer(line):
            if _existing(line, match.start(), match.end()) or _CODE.search(
                line[: match.start()]
            ):
                continue
            for verb, kind in verbs:
                # A request verb must come before the file kind, close to it. A kind before the
                # verb ("Không cần Word, tạo file Excel") would slice to an empty gap.
                if match.start() < verb.end():
                    continue
                gap = line[verb.end() : match.start()]
                if len(gap) > WINDOW or _GAP_NEGATION.search(gap):
                    continue
                if kind == "want":
                    accepted = _object_gap(gap)
                elif kind == "convert":
                    accepted = bool(_CONVERT_TARGET.search(gap)) and not _READ.search(
                        gap
                    )
                else:
                    accepted = not (_READ.search(gap) or _SUBJECT_END.search(gap))
                if accepted:
                    found.add(name)
                    break
            if name in found:
                break
    return found


def _asks_for_image(line):
    for pattern in (_CREATE_IMAGE, _WANT_IMAGE, _CREATE_HINH):
        for match in pattern.finditer(line):
            if _requested(line[: match.start()]) and not _EXISTING_IMAGE.match(
                line[match.end() :]
            ):
                return True
    for match in _DRAW.finditer(line):
        following = line[match.end() : match.end() + 30]
        if _requested(line[: match.start()]) and not _NOT_IMAGE.search(following):
            return True
    return False


def _line_kinds(line):
    found = _document_kinds(line)
    if _asks_for_image(line):
        found.add("image.generate")
    return found


def _agrees(text):
    """Whether the whole message is a short agreement such as "Có, làm đi" or "Yes please"."""
    words = re.findall(rf"{LETTER}+(?:'{LETTER}+)?", text)
    return (
        0 < len(words) <= REPLY_MAX_WORDS
        and all(word in REPLY_WORDS for word in words)
        and any(word in AGREE_WORDS for word in words)
    )


def _offered(previous):
    """The kinds a previous assistant turn offered to create, from its offering sentences only."""
    found = set()
    tail = _normalize(previous)[-OFFER_CHARS:]
    for sentence in _SENTENCE.findall(tail):
        if _OFFER.search(sentence):
            found |= _line_kinds(sentence)
    return found


def creation_intent(text, previous=None):
    """Return the registry creation tool names the message asks for; empty when none.

    ``previous`` is the text of the assistant turn right before this message, when there is
    one; only a short agreeing reply uses it, and only for kinds that turn offered to create.
    """
    if not isinstance(text, str) or not text.strip():
        return frozenset()
    normalized = _normalize(text)
    found = set()
    for line in normalized.splitlines():
        found |= _line_kinds(line)
    if not found and isinstance(previous, str) and _agrees(normalized):
        found = _offered(previous)
    return frozenset(found)
