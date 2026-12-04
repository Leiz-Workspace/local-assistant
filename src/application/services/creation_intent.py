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

import bisect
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
# Matched at the end of the kind with match(line, end), so no slice is copied per match.
_EXISTING_AFTER = re.compile(EXISTING_AFTER.removeprefix("^"), re.IGNORECASE)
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
_EXISTING_IMAGE = re.compile(EXISTING_IMAGE.removeprefix("^"), re.IGNORECASE)
_DRAW = re.compile(_word(DRAW_VERB), re.IGNORECASE)
_NOT_IMAGE = re.compile(_word(NOT_IMAGE), re.IGNORECASE)
_OFFER = re.compile(_word(OFFER), re.IGNORECASE)
_SENTENCE = re.compile(r"[^.!?\n]+[.!?]*")


def _normalize(text):
    text = unicodedata.normalize("NFC", text).lower()
    return text.replace("’", "'").replace("‘", "'")


# The checks on the text right before or after a match are anchored at that match and short,
# so each one reads only this many characters around it: a long message stays linear.
NEAR = 400


_NON_SPACE = re.compile(r"\S")


def _ends_before(pattern, text, end):
    """Whether ``pattern`` (anchored with ``$``) matches text[:end], reading only near ``end``."""
    return pattern.search(text, max(0, end - NEAR), end) is not None


def _requested(text, end):
    """Whether a verb at ``end`` in ``text`` is a request, not negated or a how-to."""
    return not (_ends_before(_NEGATION, text, end) or _ends_before(_HOW_TO, text, end))


def _first_end(pattern, text):
    """The end of the first match of an unanchored pattern, or None."""
    match = pattern.search(text)
    return match.end() if match else None


def _existing(line, start, end):
    """Whether the kind at line[start:end] names a file that already exists."""
    return _ends_before(_EXISTING_BEFORE, line, start) or bool(
        _EXISTING_AFTER.match(line, end)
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
    verbs = sorted(
        ((m, kind) for m, kind in verbs if _requested(line, m.start())),
        key=lambda item: item[0].end(),
    )
    ends = [verb.end() for verb, _ in verbs]
    code = _first_end(_CODE, line)
    found = set()
    for name, pattern in _KINDS.items():
        for match in pattern.finditer(line):
            if _existing(line, match.start(), match.end()) or (
                code is not None and code <= match.start()
            ):
                continue
            # A request verb must come before the file kind, close to it (at most WINDOW
            # characters between them). A kind before the verb ("Không cần Word, tạo file
            # Excel") never pairs with it.
            low = bisect.bisect_left(ends, match.start() - WINDOW)
            high = bisect.bisect_right(ends, match.start())
            for verb, kind in verbs[low:high]:
                gap = line[verb.end() : match.start()]
                if _GAP_NEGATION.search(gap):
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
            if _requested(line, match.start()) and not _EXISTING_IMAGE.match(
                line, match.end()
            ):
                return True
    for match in _DRAW.finditer(line):
        following = line[match.end() : match.end() + 30]
        if _requested(line, match.start()) and not _NOT_IMAGE.search(following):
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


# Explicit memory requests (ADR-203 §16). The O2 catalog offers memory.remember beyond the
# measured cap only when the user's own latest message asks the assistant to remember
# something. Like creation intent this only narrows: the model still decides, and the tool
# keeps its effect W, so a call still stops with approval_required. This is a heuristic:
# questions, recall, reported speech and quoted or translated text are refused, and a miss
# costs one rephrase, but an instruction for the current answer ("Hãy nhớ trả lời ngắn")
# still counts.
MEMORY_LEAD = r"(?:(?:từ giờ|từ nay|từ bây giờ|sau này|ok|okay|vậy|bạn|cậu)[,\s]+)*"
MEMORY_REQUEST = (
    r"hãy (?:ghi )?nhớ|(?:ghi )?nhớ (?:giúp|hộ|giùm|dùm)|"
    r"(?:làm ơn|vui lòng|nhờ bạn|nhờ|xin) (?:hãy )?(?:ghi )?nhớ|"
    r"đừng quên (?:rằng|là)|"
    r"(?:lưu|ghi|thêm)(?: lại)?(?: điều này| việc này| thông tin này| cái này)? vào "
    r"(?:trí nhớ|bộ nhớ của (?:bạn|cậu|em))|"
    r"please remember|(?:don't|do not|never) forget (?:that|this|my|i)|"
    r"(?:save|add|store|put|commit|keep) (?:this|that|it|these) (?:to|in|into) "
    r"(?:your |long-term )?memory|(?:save|add|store) (?:to|in|into) your memory"
)
# Only at the start of a sentence: "Ghi nhớ: ...", "Nhớ rằng ...", "Remember that ...".
# Elsewhere these are statements ("Tôi nhớ rằng ...", "I remember that ...") or nouns
# ("biên bản ghi nhớ").
MEMORY_START = (
    rf"^\s*{MEMORY_LEAD}(?:ghi nhớ(?!\s+của)|nhớ rằng|nhớ kỹ)(?!{LETTER})|"
    r"^\s*(?:(?:please|pls|kindly|also|and|just|now|ok|okay|hey|so)[,\s]+)*"
    r"remember(?:\s+(?:that|this|my|i|i'm|i've|we|our)(?!" + LETTER + r")|\s*:)"
)
# Recalling or asking, not a request to remember.
MEMORY_QUESTION = (
    r"(?:có|còn) (?:ghi )?nhớ|nhớ (?:lại|ra|xem|nổi|gì)|"
    r"(?:giúp|hộ|giùm|dùm)(?: (?:mình|tôi|em|tớ|anh|chị|cậu))? xem|"
    r"(?:do|did|can|could|will|would) you (?:still )?remember|"
    r"remember (?:when|what|how|who|where|whether|if)"
)
# A sentence ending in a question particle or a question word asks without a "?":
# "Nhớ giúp mình được không", "Hãy nhớ giúp mình tên bài hát đó là gì", "... của ai".
MEMORY_TAIL = (
    r"(?<!" + LETTER + r")(?:không|chưa|chứ|hả|nhỉ|ko|gì|đâu|ai|nào|mấy|chi|bao nhiêu|"
    r"bao giờ|bao lâu|thế nào|ra sao|(?<!ngôi )sao|what|where|who|whom|whose|which|why|how|"
    r"when)(?:\s+(?:vậy|thế|ạ|à|hả|đấy|đó|nhỉ|bạn|ơi))*[\s.!]*$"
)
# The words are someone else's text being quoted, translated or discussed, not a request:
# "Dịch sang tiếng Anh: Hãy nhớ mang ô", "Phân tích bài thơ Hãy nhớ lấy lời tôi".
MEMORY_TEXT_BEFORE = (
    r"dịch|translate|translation|phân tích|giải thích|analy[sz]e|explain|bài thơ|bài hát|"
    r"câu thơ|câu hát|câu nói|câu văn|lời bài hát|tựa đề|tiêu đề|bộ phim|cuốn sách|"
    r"khẩu hiệu|poem|song|lyrics?|quote|phrase|sentence|title|movie|film|slogan"
)
MEMORY_TEXT_ANYWHERE = r"lyrics?|lời bài hát|nghĩa là gì|nghĩa gì|nghĩa là sao|meaning of|what does|bản dịch"
# Reported speech: someone asks the speaker, not the assistant ("Ông ấy nhờ tôi nhớ giúp",
# "He told me to remember"), or the request is quoted after a speech verb ("Anh ấy bảo: hãy
# nhớ mang ô", "Mẹ dặn hãy nhớ").
FIRST_PERSON = r"tôi|mình|tớ|tao|chúng tôi|chúng mình|bọn mình|me|us"
MEMORY_REPORTED = (
    r"(?:nhờ|bảo|dặn|kêu|bắt|yêu cầu|muốn|cần|asked|asks|told|tells|wants?|needs?)\s+"
    rf"(?:{FIRST_PERSON})(?:\s+(?:hãy|phải|nên|cố|to|please))?\s*$|"
    r"(?:bảo|dặn|kêu)(?:\s+(?:" + FIRST_PERSON + r"|anh ấy|chị ấy|họ))?\s*[:\"]?\s*$|"
    r"(?:nói|kể|viết|hát|hỏi|said|says|say|told|tells|wrote|writes|asked|asks|sang|sings)"
    r"(?:\s+(?:với\s+)?(?:" + FIRST_PERSON + r"|him|her|them|anh ấy|chị ấy|họ))?"
    r"\s*(?:[:\"]|rằng|là|that)\s*$"
)
# A bare "(ghi) nhớ giúp/hộ" is a request only where an imperative can stand: at the start of a
# sentence or clause, or right after an addressee or lead ("Bạn ơi, nhớ giúp mình ...",
# "Tôi muốn bạn nhớ giúp tôi ..."). After a noun it describes something that helps memorise:
# "Mẹo nhớ giúp học từ vựng", "hàm nhớ giúp cache kết quả".
MEMORY_ADDRESS = (
    r"(?:^|[,;:\-–(]|(?<!"
    + LETTER
    + r")(?:bạn|cậu|em|anh|chị|ơi|và|rồi|thì|còn|từ giờ|"
    r"từ nay|từ bây giờ|sau này|ok|okay|vậy))\s*$"
)
# Quoted text is someone else's words: "Bài hát 'Hãy nhớ tên anh' của ai". An apostrophe
# inside a word ("don't", "I'm") never opens or closes a quote.
QUOTED = (
    r"\"[^\"\n]*\"|“[^“”\n]*”|«[^«»\n]*»|`[^`\n]*`|"
    r"(?<!" + LETTER + r")'[^'\n]*'(?!" + LETTER + r")"
)

_MEMORY_REQUEST = re.compile(_word(MEMORY_REQUEST), re.IGNORECASE)
_MEMORY_START = re.compile(MEMORY_START, re.IGNORECASE)
_MEMORY_QUESTION = re.compile(_word(MEMORY_QUESTION), re.IGNORECASE)
_MEMORY_TAIL = re.compile(MEMORY_TAIL, re.IGNORECASE)
_MEMORY_TEXT_BEFORE = re.compile(_word(MEMORY_TEXT_BEFORE), re.IGNORECASE)
_MEMORY_TEXT_ANYWHERE = re.compile(_word(MEMORY_TEXT_ANYWHERE), re.IGNORECASE)
_MEMORY_REPORTED = re.compile(rf"(?<!{LETTER})(?:{MEMORY_REPORTED})", re.IGNORECASE)
_MEMORY_ADDRESS = re.compile(MEMORY_ADDRESS, re.IGNORECASE)
_QUOTED = re.compile(QUOTED)


def _asks_to_remember(sentence):
    if sentence.rstrip().endswith("?") or _MEMORY_TAIL.search(sentence):
        return False
    if _MEMORY_QUESTION.search(sentence) or _MEMORY_TEXT_ANYWHERE.search(sentence):
        return False
    if _MEMORY_START.search(sentence):
        return True
    text_before = _first_end(_MEMORY_TEXT_BEFORE, sentence)
    for match in _MEMORY_REQUEST.finditer(sentence):
        start = match.start()
        if not _requested(sentence, start):
            continue
        if _ends_before(_MEMORY_REPORTED, sentence, start) or (
            text_before is not None and text_before <= start
        ):
            continue
        bare = match.group().startswith(("nhớ", "ghi nhớ"))
        if bare and not _memory_addressed(sentence, start):
            continue
        return True
    return False


def _memory_addressed(sentence, start):
    """Whether the text before ``start`` ends where an imperative can stand."""
    if _NON_SPACE.search(sentence, 0, start) is None:
        return True
    return _ends_before(_MEMORY_ADDRESS, sentence, start)


# The request words that open a message asking to remember ("Hãy nhớ giúp mình: ...",
# "Please remember that ..."), removed so the host proposes only the fact itself. A pronoun is
# part of the request only after "giúp/hộ/giùm/dùm" ("Nhớ giúp tôi: ..."); after a bare "hãy
# nhớ" it starts the fact ("Hãy nhớ tôi là người Huế").
_MEMORY_LEAD_IN = re.compile(
    r"^\s*(?:(?:từ giờ|từ nay|từ bây giờ|sau này|ok|okay|vậy|bạn ơi|cậu ơi|em ơi|bạn|cậu|"
    r"please|pls|kindly|also|and|just|now|hey|so)[,\s]+)*"
    r"(?:(?:hãy\s+(?:ghi\s+)?nhớ|ghi\s+nhớ|nhớ|(?:làm ơn|vui lòng|nhờ bạn|nhờ|xin)\s+(?:hãy\s+)?"
    r"(?:ghi\s+)?nhớ)\s+(?:giúp|hộ|giùm|dùm)(?:\s+(?:mình|tôi|em|tớ|anh|chị|me))?"
    r"|hãy\s+(?:ghi\s+)?nhớ|ghi\s+nhớ|nhớ\s+rằng|nhớ\s+kỹ"
    r"|(?:làm ơn|vui lòng|nhờ bạn|nhờ|xin)\s+(?:hãy\s+)?(?:ghi\s+)?nhớ"
    r"|đừng\s+quên|(?:lưu|ghi|thêm)(?:\s+lại)?(?:\s+(?:điều|việc|thông tin|cái)\s+này)?\s+vào\s+"
    r"(?:trí\s+nhớ|bộ\s+nhớ)(?:\s+của\s+(?:bạn|cậu|em))?|remember|(?:don't|do not|never)\s+"
    r"forget|(?:save|add|store|put|keep)\s+(?:this|that|it)?\s*(?:to|in|into)\s+"
    r"(?:your\s+|long-term\s+)?memory)"
    rf"(?:\s+(?:điều\s+này|cái\s+này|thông\s+tin\s+này|this|nhé|nha|nhá|đi))*(?!{LETTER})"
    r"\s*(?:[:,\-–]\s*)?(?:(?:rằng|là|that)(?!" + LETTER + r")\s*)?",
    re.IGNORECASE,
)
# The same request after the fact: "Mình tên Lan, nhớ giúp mình nhé.", "My name is Lan, please
# remember that."
_MEMORY_LEAD_OUT = re.compile(
    r"[,;\-–]\s*(?:(?:bạn|cậu|please)\s+)?(?:hãy\s+)?(?:(?:ghi\s+)?nhớ(?:\s+(?:giúp|hộ|giùm|dùm))?"
    r"(?:\s+(?:mình|tôi|em|tớ|anh|chị))?|remember(?:\s+(?:that|this|it))?)"
    rf"(?:\s+(?:nhé|nha|nhá|đi|nhá|giùm|với))*(?!{LETTER})\s*[.!]*\s*$",
    re.IGNORECASE,
)
# A remainder that only points at something ("điều đó", "nội dung trên", "what I just said")
# gives no fact the host could propose.
_MEMORY_REFERENCE = re.compile(
    r"^(?:điều\s+(?:đó|này|ấy)|cái\s+(?:đó|này)|nội\s+dung\s+(?:trên|này|đó)|những\s+gì\s+.*"
    r"|that|this|it|what\s+i\s+(?:just\s+)?(?:said|wrote|told\s+you)|these|those)[\s.!]*$",
    re.IGNORECASE,
)
_SECOND_SENTENCE = re.compile(r"[.!?;](?:\s+|$)(?=\S)")
MEMORY_FACT_MAX = 2000


def memory_fact(text):
    """Return the fact a message asking only to remember gives, without its request words.

    Used when ``memory_intent`` is true and the model answered without proposing
    ``memory.remember``; the owner still reviews the proposal before anything is written.
    Returns None unless the whole message is one request to remember a fact (a single line,
    one sentence, the request words at its start or end), so a message that also asks for
    something else keeps the model's answer.
    """
    if not memory_intent(text):
        return None
    text = unicodedata.normalize("NFC", text).strip()
    if "\n" in text or len(text) > MEMORY_FACT_MAX:
        return None
    lead = _MEMORY_LEAD_IN.match(text)
    if lead and lead.end() > 0:
        fact = text[lead.end() :].strip()
    else:
        tail = _MEMORY_LEAD_OUT.search(text)
        if tail is None:
            return None
        fact = text[: tail.start()].strip()
        if fact and fact[-1] not in ".!":
            fact += "."
    if (
        not re.search(r"[^\W_]", fact)
        or _MEMORY_REFERENCE.match(fact)
        or _SECOND_SENTENCE.search(fact)
        or memory_intent(fact)
    ):
        return None
    first, _, rest = fact.partition(" ")
    if (
        first[:1].islower()
        and len(first[:1].upper()) == 1
        and first[1:] == first[1:].lower()
    ):
        fact = first[:1].upper() + first[1:] + (" " + rest if rest else "")
    return fact


def memory_intent(text):
    """Return True when the message itself asks the assistant to remember something."""
    if not isinstance(text, str) or not text.strip():
        return False
    for line in _normalize(text).splitlines():
        line = _QUOTED.sub(" ", line)
        if any(_asks_to_remember(sentence) for sentence in _SENTENCE.findall(line)):
            return True
    return False


# A computation the user asks for in their own message (ADR-203 §16). Offering calc after
# every read made CORE call it on plain reading tasks (TPE-2 2026-12-04: M/en 0/20), so calc
# follows a read only when the message itself asks to compute. COMPUTE_WORDS and _MACHINE are
# the source of truth for what counts: COMPUTE_WORDS refuses "tính năng/cách/chất", "tổng
# hợp/quan/thống/kết/công ty/giám đốc/thể/cộng đồng" and "cộng đồng/hòa/sự/tác" outright;
# "tính từ/đến/tới/ra" and "cộng với" count only with a quantity question on the same line
# (_QUANTITY_CUE: "bao nhiêu", "mấy", "how much/many"), so a year ("tính đến năm 2025") is not
# one. A number with a percent sign ("20% of 85", "giảm 20%") counts on its own.
COMPUTE_WORDS = (
    r"tính(?!\s+(?:năng|cách|chất|từ|đến|tới|ra))"
    r"|tính\s+toán|tổng(?!\s+(?:hợp|quan|thống|kết|công\s+ty|giám\s+đốc|thể|cộng\s+đồng))"
    r"|cộng(?!\s+(?:đồng|hòa|hoà|sự|tác|với))|trung\s+bình|bình\s+quân|phần\s+trăm"
    r"|chênh\s+lệch|calculate|calculation|compute|sums?|totals?|add\s+up|averages?|median"
    r"|percent(?:ages?)?|\d+(?:[.,]\d+)?\s*%|bao\s+nhiêu\s*%"
)
_COMPUTE = re.compile(rf"(?<!{LETTER})(?:{COMPUTE_WORDS})(?!{LETTER})", re.IGNORECASE)
# "Tính đến cuối năm thì lãi bao nhiêu?" asks to compute; "tính đến nay" (as of now) does not.
_CUED_COMPUTE = re.compile(
    rf"(?<!{LETTER})(?:tính\s+(?:từ|đến|tới|ra)|cộng\s+với)(?!{LETTER})", re.IGNORECASE
)
_QUANTITY_CUE = re.compile(
    rf"(?<!{LETTER})(?:bao\s+nhiêu|mấy|how\s+(?:much|many))(?!{LETTER})", re.IGNORECASE
)
# A word after "tính" that keeps it a request even after a noun context ("về tính tổng").
_TINH_REQUEST = (
    r"tổng|trung\s+bình|giúp|hộ|lại|thử|ra|bao\s+nhiêu|được|hết|tiền|lãi|phần\s+trăm"
    r"|chênh\s+lệch|cộng|phí|thuế|lương|điểm|số|ngày|giờ|thời\s+gian|chi\s+phí|\d"
)
# Quantity nouns that make "sum up …" an addition even before a word one summarises.
_SUM_QUANTITY = (
    r"costs?|totals?|numbers|figures|revenues?|sales|amounts|values|prices|expenses|hours"
    r"|payments|scores|points\s+[^\W\d_]+\s+[^\W\d_]+\s+scored"
)
# Nouns that contain a compute word but name a thing, not a calculation: "máy (vi) tính"
# (computer), "bảng tính" (spreadsheet), "thuộc tính" (attribute), "Tổng cục", "Cộng sản",
# "sum up" (summarise), "total solar eclipse", "Compute Engine" and the like. Each is kept when
# a computing continuation follows ("cá tính bao nhiêu tiền", "Cộng sản lượng", "tiền công
# cộng tiền thưởng"). "sum up" is stripped only before something one summarises ("sum up the
# article", "sum up in three bullets") or at the end of the line. A "tính" that names a quality
# ("tính bảo mật", "tính cấp thiết", "tính toán lượng tử") and an English compute noun
# ("compute module") are stripped only after a word that makes them a noun ("về tính bảo mật",
# "phân tích tính khả thi", "the compute module"), so "Tính hiệu quả ROI" stays a request.
_MACHINE = re.compile(
    rf"(?<!{LETTER})(?:"
    r"(?:máy\s+(?:vi\s+)?|bảng\s+|thuộc\s+|giới\s+|cá\s+|dự\s+|định\s+|đặc\s+|bản\s+|vi\s+)tính"
    r"(?!\s+(?:bao\s+nhiêu|toán|giúp|hộ|tiền|ra|thử|lại|hết|được|tổng|chi\s+phí|ngân\s+sách|\d))"
    rf"|(?P<quality>tính)(?=\s+{LETTER})(?!\s+(?:{_TINH_REQUEST})(?!{LETTER}))"
    r"|tổng\s+(?:cục|bí\s+thư|thư\s+ký|đài|biên\s+tập|tuyển\s+cử|quát|liên\s+đoàn|lãnh\s+sự"
    r"|tham\s+mưu|tiến\s+công|tấn\s+công|khởi\s+nghĩa|đại\s+lý|kho|công\s+trình\s+sư"
    r"|động\s+viên)"
    r"|cộng\s+sản(?!\s+(?:lượng|phẩm|xuất))|cộng\s+hưởng"
    r"|công\s+cộng(?!\s+(?:tiền|phụ\s+cấp|thưởng|lương|thêm|với|\d))"
    rf"|sum\s+up(?=\s*(?:$|[.,;:!?])|(?:\s+(?!(?:{_SUM_QUANTITY})(?!{LETTER})){LETTER}+){{0,3}}?"
    r"\s+(?:article|page|report|notes?|points?|changes|meeting|discussion|findings|documents?"
    r"|doc|text|story|chapter|paper|book|video|thread|conversation|emails?|ideas|arguments|plot"
    r"|lesson|content|section|it|everything|in\s+[^\W\d_]+\s+(?:bullets?|sentences?|words|lines"
    rf"|paragraphs?))(?!{LETTER})(?!\s+(?:{_SUM_QUANTITY})(?!{LETTER})))"
    r"|sum\s+types?|total\s+(?:solar|lunar)\s+eclipses?|total\s+war|total\s+commander"
    r"|average\s+(?:person|people|reader)(?!\s+(?:rating|spend|spending|count|age|time|score"
    r"|income|salary|cost|revenue))"
    r"|compute\s+(?:engine|cloud)|compute-[^\W\d_]+"
    r"|(?P<noun>compute\s+(?:modules?|pricing|instances?|nodes?|resources?))"
    rf")(?!{LETTER})",
    re.IGNORECASE,
)
_QUALITY_CONTEXT = frozenset(
    "về của có các sự độ bảo đảm tăng giảm cao thấp nâng cường kém thiếu mất tới đến tra giá"
    " tính minh chứng tích cứu xét mạnh hiểu với biết nêu rõ bàn luận xét tắt tả bày thích cập".split()
)
_PRONOUNS = frozenset("bạn anh chị em mình tôi cậu ông bà cô chú tớ".split())
_REQUEST_AFTER = re.compile(r"\s+(?:\S+\s+){0,4}?(?:giúp|hộ)(?!\S)", re.IGNORECASE)
_NOUN_CONTEXT = frozenset(
    "the a an our your their its of for on about this that cloud".split()
)
# Only the last two words before a match are read, from a short window so a long message
# stays linear.
_LOOKBACK = 80


def _strip_noun(match):
    kind = "quality" if match["quality"] else "noun" if match["noun"] else None
    if kind:
        window = match.string[max(0, match.start() - _LOOKBACK) : match.start()]
        before = [word.strip(",.;:!?()\"'").lower() for word in window.split()[-3:]]
        previous = before[-1] if before else ""
        if previous not in (_QUALITY_CONTEXT if kind == "quality" else _NOUN_CONTEXT):
            return match[0]
        # "Bạn có tính hiệu quả đầu tư giúp mình không?" asks to compute; "Kế hoạch của mình
        # có tính khả thi không?" (an owner after "của", not a subject) does not.
        if previous == "có" and (
            (
                len(before) > 1
                and before[-2] in _PRONOUNS
                and (len(before) < 3 or before[-3] != "của")
            )
            or _REQUEST_AFTER.match(match.string, match.end())
        ):
            return match[0]
    return " "


def compute_intent(text):
    """Return True when the message itself asks for a calculation over some values."""
    if not isinstance(text, str) or not text.strip():
        return False
    for line in _normalize(text).splitlines():
        line = _MACHINE.sub(_strip_noun, _QUOTED.sub(" ", line))
        if _COMPUTE.search(line):
            return True
        if _CUED_COMPUTE.search(line) and _QUANTITY_CUE.search(line):
            return True
    return False
