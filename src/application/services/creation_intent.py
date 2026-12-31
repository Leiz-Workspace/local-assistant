"""Detect, on the host, which kinds of new artifact the user's own message asks to create.

The agent offers an effect-A creation tool only when the current user message asks for that
kind of file or an image. Measured on 2026-12-03: offering creation tools on every turn made the
model create unrequested files after reading (148 unrequested calls in 460 cases). This only
narrows the catalog; the model still decides whether to call the tool.

A short affirmative reply ("Có, làm đi", "Yes please") asks for whatever the previous assistant
turn offered to create, so the caller may pass that turn as ``previous``. Anything ambiguous asks
for nothing: a missed request costs one rephrase, an unrequested file is what this guards against.
"""

from __future__ import annotations

import bisect
import functools
import re
import unicodedata

from src.application.services.unaccented_request import (
    says_yes,
    with_accents,
    with_music_accents,
)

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
    # ADR-209 §8.3. "pdf" covers "tệp pdf" and "file pdf".
    "doc.create_pdf": r"pdf",
    "deck.create_pptx": (
        r"pptx|power\s?point|slides?|bài thuyết trình|bài trình chiếu|bản trình chiếu|deck"
    ),
}
# Converting an existing file to PDF is /convert's job (file.convert), not a new document:
# "chuyển file này sang pdf" never asks for doc.create_pdf.
NO_CONVERT_KINDS = frozenset({"doc.create_pdf"})
# With a create verb too, "lưu file Word này thành pdf" / "save this file as PDF" converts: a
# conversion target right before the kind and an existing or office file in the gap.
CONVERT_SOURCE = (
    r"này|đó|kia|ấy|bên trên|ở trên|đính kèm|vừa gửi|đã gửi|this|that|these|those|attached|"
    r"above|uploaded|word|docx|excel|xlsx|markdown|csv|pptx|powerpoint|slides?"
)
# Between the verb and the kind these words mean the file is read or explained, not created:
# "Viết giải thích về file Word", "Write a review of …". "dịch vụ" (service) is no translation.
READ_WORDS = (
    r"đọc|giải thích|phân tích|dịch(?!\s+(?:vụ|bệnh))|nhận xét|caption|mô tả|read|explain|analy[sz]e|analysis|"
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
    r"vba|bash|shell|lệnh|command|"
    # "Kịch bản chương trình tất niên", "chương trình họp": an event, not software.
    r"(?<!kịch bản )(?<!nội dung )(?<!về )chương trình(?!\s+(?:họp|văn nghệ|lễ|hội|tất niên|"
    r"sự kiện|khuyến mãi|khuyến mại|đào tạo|học|giảng dạy|du lịch|tham quan|giao lưu|"
    r"tổng kết|kỷ niệm|khai|thiện nguyện|từ thiện|tập huấn|tri ân|năm|tết|trung thu|noel|"
    r"giáng sinh|sinh nhật|cưới))|program|function|hàm|macro|công thức|formula"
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
NEGATION_KEYWORD = (
    r"đừng|không|chẳng|chưa|khỏi|ko|don't|dont|do not|doesn't|didn't|can't|cannot|can not|"
    r"won't|shouldn't|no need to|not|never"
)
NEGATION_FILLER = (
    r"cần|muốn|phải|nên|được|hãy|có|thể|ai|bạn|mình|tôi|em|need to|want to|have to|to|"
    r"you|me|bother|i|we"
)
NEGATION = rf"(?:{NEGATION_KEYWORD})(?:\s+(?:{NEGATION_FILLER}))*\s+$"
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
    r"hình nền|image|picture|illustration|painting|photo|drawing|artwork|logo|wallpaper|"
    # A poster made as a document or a web page is not an image.
    r"(?:poster|áp phích)(?!.{0,60}(?<!\w)(?:word|docx|powerpoint|pptx|slides?|pdf|html|css)(?!\w))"
)
# "hình" alone is an image only right after the verb: "tạo hình con mèo", not "tạo file có hình".
BARE_HINH = r"hình(?!\s+(?:thức|như|dạng|học|tượng|ảnh hưởng|nền tảng))"
# Writing or exporting is never how a picture is made: "Write a caption for this photo".
IMAGE_VERB = rf"tạo|{LAM}|create|make|produce|generate|render|design|thiết kế"
IMAGE_WANT = rf"{WANT_VERB}|give me"
# "Minh họa" also asks for an example or an explanation, so it needs something to look at.
DRAW_VERB = (
    r"vẽ|draw|paint|sketch|illustrate|"
    r"(?<!ví dụ )(?<!hình )(?<!ảnh )(?<!tranh )(?<!code )"
    r"minh h(?:ọa|oạ)(?=(?:\s+(?:cho|giúp|tôi|mình|em|một|1))*\s+"
    r"(?:cảnh(?! báo| giác| cáo)|khung cảnh|phong cảnh|chân dung|nhân vật|con vật|bìa))"
)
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
    r"sửa|edit|chỉnh|đọc|read|tải|download|upload|html|css|web|website|code"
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
_CONVERT_SOURCE = re.compile(_word(CONVERT_SOURCE), re.IGNORECASE)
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


# The checks on the text right before a match (HOW_TO, EXISTING_BEFORE, MEMORY_REPORTED,
# MEMORY_ADDRESS) end there and span a few words, so each reads only the TOKEN_SPAN words before
# the match. Inside one word they read at most a short keyword at its end (or the whole word as
# an opaque \S+), and of a run of spaces only whether it is one plain space. So when those words
# are long, each is cut to its first and last LONG_WORD characters and each long run of spaces to
# four characters before the check runs (_compact). That gives the same result as reading the
# whole text before the match while a long message, even one long word holding many matches,
# stays linear. NEGATION may carry any number of fillers ("không cần cần ... tạo"), so it is
# decided per word instead (see _negation_ends).
TOKEN_SPAN = 16
LONG_WORD = 40
LONG_SPACE = 4
DIRECT_SPAN = 256
_TOKEN = re.compile(r"\S+")
_SPACE_END = re.compile(r"\s\Z")
_NEGATION_KEYWORD_END = re.compile(
    rf"(?<!{LETTER})(?:{NEGATION_KEYWORD})\Z", re.IGNORECASE
)
_NEGATION_KEYWORD_LENGTH = max(len(word) for word in NEGATION_KEYWORD.split("|"))
_NEGATION_FILLER = re.compile(rf"(?:{NEGATION_FILLER})", re.IGNORECASE)


@functools.lru_cache(maxsize=32)
def _tokens(text):
    """Word starts, ends and lowercased words of one line or sentence."""
    starts, ends, words = [], [], []
    for match in _TOKEN.finditer(text):
        starts.append(match.start())
        ends.append(match.end())
        words.append(match[0].lower())
    return starts, ends, words


@functools.lru_cache(maxsize=32)
def _negation_ends(text):
    """For each word, whether NEGATION without its trailing spaces matches ending at that word.

    A keyword ends a word; each filler is one word, or two joined by one space, after spaces.
    So a word closes a negation when a keyword ends there, or when it is a filler and the
    word before the filler closes one.
    """
    starts, ends, _ = _tokens(text)
    closes = []
    for index, end in enumerate(ends):
        closed = (
            _NEGATION_KEYWORD_END.search(
                text, max(0, end - _NEGATION_KEYWORD_LENGTH), end
            )
            is not None
        )
        if not closed and index >= 1 and closes[index - 1]:
            closed = _NEGATION_FILLER.fullmatch(text, starts[index], end) is not None
        if not closed and index >= 2 and closes[index - 2]:
            closed = (
                _NEGATION_FILLER.fullmatch(text, starts[index - 1], end) is not None
            )
        closes.append(closed)
    return closes


def _negated(text, end):
    """Whether NEGATION matches text[:end], in time independent of the text before ``end``."""
    if end == 0 or _SPACE_END.search(text, end - 1, end) is None:
        return False
    count = bisect.bisect_left(_tokens(text)[0], end)
    return count > 0 and _negation_ends(text)[count - 1]


def _cut_word(text, start, end):
    """text[start:end], one word or part of one, cut to its first and last LONG_WORD characters."""
    if end - start > 2 * LONG_WORD:
        return text[start : start + LONG_WORD] + text[end - LONG_WORD : end]
    return text[start:end]


def _cut_space(text, start, end):
    """text[start:end], a run of spaces, cut to its first and last two characters."""
    if end - start > LONG_SPACE:
        return text[start : start + 2] + text[end - 2 : end]
    return text[start:end]


@functools.lru_cache(maxsize=32)
def _compact(text):
    """The text with every word and run of spaces cut, and where each word starts in it."""
    starts, ends, _ = _tokens(text)
    pieces, offsets, length, previous = [], [], 0, 0
    for start, end in zip(starts, ends):
        gap = _cut_space(text, previous, start)
        word = _cut_word(text, start, end)
        pieces.append(gap)
        offsets.append(length + len(gap))
        pieces.append(word)
        length += len(gap) + len(word)
        previous = end
    return "".join(pieces), offsets


def _words_before(text, end, number):
    """The last ``number`` words before ``end``, lowercased; a word that runs past ``end`` is cut
    there ("có,tính" gives "có,"), and a long one as in _cut_word."""
    starts, ends, words = _tokens(text)
    count = bisect.bisect_left(starts, end)
    found = words[max(0, count - number) : count]
    if found and ends[count - 1] > end:
        found[-1] = _cut_word(text, starts[count - 1], end).lower()
    return found


def _ends_before(pattern, text, end):
    """Whether a bounded check (anchored with ``$``) matches text[:end] (see TOKEN_SPAN)."""
    starts, ends, _ = _tokens(text)
    count = bisect.bisect_left(starts, end)
    first = max(0, count - TOKEN_SPAN)
    begin = starts[first] if first else 0
    if end - begin <= DIRECT_SPAN:
        return pattern.search(text, begin, end) is not None
    if count == 0:
        return pattern.search(_cut_space(text, 0, end)) is not None
    compact, offsets = _compact(text)
    last = count - 1
    # One space of the text before the window keeps lookbehinds right and stops "^" there.
    lead = text[begin - 1] if first else ""
    query = (
        lead
        + compact[offsets[first] if first else 0 : offsets[last]]
        + _cut_word(text, starts[last], min(end, ends[last]))
        + (_cut_space(text, ends[last], end) if end > ends[last] else "")
    )
    return pattern.search(query, len(lead)) is not None


def _requested(text, end):
    """Whether a verb at ``end`` in ``text`` is a request, not negated or a how-to."""
    return not (_negated(text, end) or _ends_before(_HOW_TO, text, end))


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


# A later kind joined to an accepted one ("Tạo file Word giới thiệu ... và một file Excel",
# "a Word report, an Excel file and a CSV file") shares its request verb even past WINDOW.
# The joiner must be followed by a creating article ("một", "thêm", "a", "an", "another"),
# so a topic ("giữa Google Sheets và Excel", "kết nối Power BI với Excel") or an existing
# file ("và file Excel mình gửi") never joins. Post-sweep review 2026-12-05.
_JOINED = re.compile(
    r"(?:\b(?:và|cùng|kèm|and|plus)|,)\s+(?:cả\s+)?(?:thêm|một|1|a|an|another|also\s+an?)"
    r"\s+(?:(?:file|tệp|bản|báo cáo|bảng)\s+)?\Z",
    re.IGNORECASE,
)
# Without the article the kind must be followed by what the new file holds: "… và file Excel danh
# sách 10 hộ" (live 2026-12-28 only the Word file was made), not "và file Excel mình gửi".
_JOINED_BARE = re.compile(
    r"(?:\b(?:và|cùng|kèm|and|plus)|,)\s+(?P<verb>(?:tạo|làm|lập|viết|soạn)\s+)?"
    r"(?P<file>(?:file|tệp|bản|bảng|bộ)\s+)?\Z",
    re.IGNORECASE,
)
# These name a new thing by themselves: "… và slide 5 trang", "… và bảng tính chi phí".
_BY_ITSELF = re.compile(r"slides?|bài|bản|bảng", re.IGNORECASE)
# The last item of a list the file is about: "hướng dẫn dùng máy in, máy chiếu và bảng tính
# Excel", "bàn giao gồm máy tính, hồ sơ và file Excel theo dõi kho". A comma before a time or a
# place ("lúc 19 giờ, ngày 2/1") makes no list.
_LISTS = re.compile(
    rf"(?<!{LETTER})(?:gồm|bao gồm|dùng|sử dụng|bàn giao|nộp|thống nhất|là|như|cách|hướng dẫn|"
    rf"kèm|cung cấp|using|including|such as)(?!{LETTER})|"
    r",(?!\s*(?:\d|ngày|thứ|chủ nhật|tại|lúc|ở|từ|cho|sáng|chiều|tối))",
    re.IGNORECASE,
)
# A verb right before the kind, or its number of pages, asks for it whatever stands before.
_ASKED = re.compile(
    r"\s+(?:\d+\s+(?:trang|slides?|tờ)|tóm tắt|tóm lược)\b", re.IGNORECASE
)
_HOLDS = re.compile(
    rf"\s+(?!(?:này|đó|kia|ấy|trên|dưới|sau|trước|cũ|gốc|sẵn|có|đã|vừa|mới|được|đang|của|mà|để|"
    r"mình|tôi|em|anh|chị|bạn|tớ|họ|chúng|gửi|đính|là|thì|không|với|và|hay|hoặc|trong|từ|"
    r"nào|ở|khi|vào|ra|sang|bằng|cho|như|bị|nhé|nha|đi|ạ|luôn|ngay|"
    rf"i|we|you|my|our|that|this|is|are|was|to|for|from|in|on|with|and|or)(?!{LETTER}))"
    rf"[^\W_]",
    re.IGNORECASE,
)
# Anywhere between the two kinds, these words decline, compare or name a source instead of
# asking for another file: "không cần Excel và một file CSV", "dựa trên ... và một file Excel".
_JOIN_BLOCK = re.compile(
    rf"(?<!{LETTER})(?:{NEGATION_KEYWORD}|ngoại trừ|trừ|thay vì|thay cho|without|except|"
    r"excluding|rather than|instead of|other than|no|giữa|between|"
    r"kết nối|connect|dựa trên|dựa vào|theo|từ|gửi|based on|from|sent|attached|đính kèm|"
    rf"hoặc|or)(?!{LETTER})",
    re.IGNORECASE,
)


def _joined(line, match, accepted):
    """Whether the kind of ``match`` is joined to an accepted kind in its sentence."""
    start = match.start()
    before = line[max(0, start - 40) : start]
    strict = False
    if not _JOINED.search(before):
        bare = _JOINED_BARE.search(before)
        named = _BY_ITSELF.match(match[0]) or (bare and bare["file"])
        if not (bare and named and _HOLDS.match(line, match.end())):
            return False
        strict = not (bare["verb"] or _ASKED.match(line, match.end()))
        start = start - len(before) + bare.start()
    for end in accepted:
        between = line[end:start]
        if (
            end <= start
            and start - end <= DIRECT_SPAN
            and not re.search(r"[.!?;]", between)
            and not _JOIN_BLOCK.search(between)
            and not _READ.search(between)
            and not (strict and _LISTS.search(between))
        ):
            return True
    return False


# The verb the message opens with: "Soạn …", "Bạn giúp mình viết …".
_OPENING = re.compile(
    r"^\W*(?:(?:hãy|bạn|em|anh|chị|ơi|vui lòng|nhờ|giúp|hộ|mình|tôi|please|can you|could you|"
    r"cho|cần|muốn|bây giờ|giờ|tiếp theo|ok|now)\W+){0,6}$",
    re.IGNORECASE,
)
# The kind as the form of the result, said last: "…, file word", "… ra file word nhé".
_OUTPUT_BEFORE = re.compile(
    r"(?:[,;:(–-]\s*|(?<!\w)(?:ra|bằng|dạng|sang|thành|định dạng|as|in|into|to)\s+)"
    r"(?:(?:ra|bằng|dưới|dạng|định dạng|thành|là|một|1|bản|cái|file|tệp|a|an|the)\s+)*$",
    re.IGNORECASE,
)
_OUTPUT_AFTER = re.compile(
    r"\s*(?:(?:document|file|nhé|nha|nhá|đi|ạ|với|giúp|hộ|cho|tôi|mình|em|luôn|ngay|please)"
    r"\b\s*)*(?:[.,;:!?)…]|$)",
    re.IGNORECASE,
)


def _is_output(line, verb, match):
    """True when the message opens with the verb and names the kind as the form of the result.

    What lies between is the content, however long it is and whatever it is about. Measured
    2026-12-27: "Tạo giấy mời sinh nhật con gái 5 tuổi lúc 5 giờ chiều chủ nhật tuần sau, file
    word" stood more than WINDOW characters apart, so no tool was offered and the model said it
    could not make Word files.
    """
    return bool(
        _OPENING.match(line[: verb.start()])
        and _OUTPUT_BEFORE.search(line, verb.end(), match.start())
        and _OUTPUT_AFTER.match(line, match.end())
    )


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
    accepted_ends = []
    pending = []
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
            far = [
                item
                for item in verbs[: min(low, high, 1)]
                if item[1] == "create" and _is_output(line, item[0], match)
            ]
            for verb, kind in [*far, *verbs[low:high]]:
                gap = line[verb.end() : match.start()]
                if _GAP_NEGATION.search(gap):
                    continue
                if (
                    name in NO_CONVERT_KINDS
                    and _CONVERT_TARGET.search(gap)
                    and _CONVERT_SOURCE.search(gap)
                ):
                    continue
                if kind == "want":
                    accepted = _object_gap(gap)
                elif kind == "convert":
                    accepted = (
                        name not in NO_CONVERT_KINDS
                        and bool(_CONVERT_TARGET.search(gap))
                        and not _READ.search(gap)
                    )
                else:
                    accepted = _is_output(line, verb, match) or not (
                        _READ.search(gap) or _SUBJECT_END.search(gap)
                    )
                if accepted:
                    found.add(name)
                    accepted_ends.append(match.end())
                    break
            if name in found:
                break
            pending.append((name, match))
    for name, match in sorted(pending, key=lambda item: item[1].start()):
        if name not in found and _joined(line, match, accepted_ends):
            found.add(name)
            accepted_ends.append(match.end())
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


def agreed_offer(text, previous):
    """What a short agreement ("Có, làm đi") says yes to: the offers of the answer before it, or ""."""
    if not (isinstance(text, str) and isinstance(previous, str)):
        return ""
    if not (_agrees(_normalize(text)) or says_yes(text)):
        return ""
    tail = _normalize(previous)[-OFFER_CHARS:]
    # A name keeps its dot, and an offer is no question any more.
    offers = re.findall(r"(?:[^.!?\n]|\.(?=\S))+[.!?]*", tail)
    return " ".join(part.strip(" .!?") for part in offers if _OFFER.search(part))


def named_documents(text):
    """The creation tools whose kind of file a message names in any way, asked for or not."""
    if not isinstance(text, str):
        return frozenset()
    line = _normalize(text)
    return frozenset(name for name, pattern in _KINDS.items() if pattern.search(line))


def creation_intent(text, previous=None):
    """Return the registry creation tool names the message asks for; empty when none.

    ``previous`` is the text of the assistant turn right before this message, when there is
    one; only a short agreeing reply uses it, and only for kinds that turn offered to create.
    A line typed without accents is read as its accented form (ADR-203 §29).
    """
    if not isinstance(text, str) or not text.strip():
        return frozenset()
    normalized = _normalize(text)
    found = set()
    for line in normalized.splitlines():
        found |= _line_kinds(with_accents(line))
    agrees = _agrees(normalized) or says_yes(normalized)
    if not found and isinstance(previous, str) and agrees:
        found = _offered(previous)
    return frozenset(found)


# Songs and background music (music.generate, ADR-234). Kept apart from ``creation_intent``: the
# caller asks only while the owner's music flag is on, so nothing changes while it is off.
MUSIC_VERB = r"tạo|làm|viết|sáng tác|soạn|sản xuất|phối|compose|make|write|create|generate|produce"
MUSIC_NOUN_VI = (
    r"(?:bài|bản|đoạn|khúc|điệu)\s+(?:hát|nhạc|ca|ru|rap|ballad|bolero|lo-?fi|rock|pop|edm|"
    r"jazz|tình ca|dân ca|vọng cổ)|ca khúc|khúc ca|tình ca|giai điệu|nhạc"
)
# "nhạc sĩ" is a composer, "bài ca dao" a folk poem, "bài ca ngợi" a text of praise; "bai ca
# canh" and "bai ca koi" are about fish.
MUSIC_NOT_AFTER_VI = (
    r"\s+(?:sĩ|sỹ|cụ|viện|công|trưởng|lý|hội|kịch|khí|phẩm của|dao|cảnh|trắc nghiệm|"
    r"ng[ợo]i|canh|koi)"
)
MUSIC_NOUN_EN = (
    r"songs?|music|tunes?|melody|melodies|jingles?|instrumentals?|instrumental tracks?|"
    r"lullaby|lullabies|ballads?|soundtracks?|backing tracks?|beats?|anthems?"
)
# Before any other word the noun is an adjective: "a music poster", "a song request form".
MUSIC_AFTER_EN = (
    r"(?=\s*(?:$|[,.;:!?)\"”])|\s+[\u2013\u2014-]\s|\s+\d|\s+(?:about|for|with|without|in|to|"
    r"that|which|called|named|titled|from|like|and|then|but|please|of|on|at|by|as|using|based|"
    r"inspired|dedicated|describing|celebrating|featuring|telling|lasting|where|when|so|my|our|"
    r"i|we|you|he|she|it|the|plus|again|now|today|too|instead|one|two|half|under|around|over|"
    rf"because|before|after|since)(?!{LETTER}))"
)
MUSIC_FILLER_VI = (
    r"một|1|hai|2|ba|3|vài|mấy|những|các|cái|thử|ngay|luôn|nhanh|mới|thêm|đi|lại|ra|"
    r"giúp|hộ|giùm|dùm|cho|tặng|tôi|mình|em|tớ|anh|chị|bạn|chúng tôi|chúng mình|con|"
    r"ngắn|riêng|nhạc và lời"
)
# "cho con gái tôi một bài hát": a receiver may stand between the verb and "một".
MUSIC_RECEIVER = (
    r"(?:cho|tặng)(?:\s+(?!(?:một|1|bài|bản|đoạn|về|theo|lời|tranh|ảnh|file|tệp|của)\b)\w+){1,5}"
    r"\s+(?:một|1)"
)
MUSIC_FILLER_EN = r"me|us|my \w+|a|an|the|some|one|new|another|just|short|original"
MUSIC_BLOCK_EN = (
    r"about|of|for|from|with|in|on|to|that|this|these|those|which|and|or|using|review|essay|"
    r"story|poem|list|playlist|lyrics?|report|document|file|app|website|page|video|"
    + CODE_WORDS
)
# Asking, not telling, is not a request: the word before the verb must open one. A person as the
# subject ("mình viết một bài hát") counts only when somebody is asked to help.
MUSIC_LEAD = (
    r"(?:^|[,.;:!?)\u2013\u2014-])\s*$|"
    r"(?:^|\W)(?:hãy|giúp|giùm|dùm|hộ|nhờ|xin|thử|bạn|cậu|mày|aevra|muốn|cần|vui lòng|vui long|"
    r"làm ơn|lam on|ơi|giờ|nào|lại|please|pls|kindly|can you|could you|would you|will you|"
    r"i want to|i need to|i'd like to|want you to|like you to|need you to|let's|help me|now|ok|"
    r"okay|hey)\s+$|"
    r"(?:giúp|hộ|giùm|dùm|cho|nhờ|với|muốn|để)\s+(?:tôi|mình|em|tớ|anh|chị|chúng tôi|bạn)\s+$|"
    r"(?:^|[,.;:!?]\s*|(?:bạn|cậu|mày|aevra)\s+)(?:có\s+)?th[ểế]\s+$|"
    # "Từ nội dung trên tạo ...": what the song is made from opens the sentence, not a person.
    r"^\s*(?:từ|dựa|theo|với)\s.*\s(?:trên|này|sau|dưới|đây|đó)\s+$"
)
MUSIC_PERSON = r"(?:^|[,.;:!?]\s*)(?:em|anh|chị|cậu)\s+(?:(?:có\s+)?th[ểế]\s+)?$"
MUSIC_HELP = r"\s*(?:giúp|hộ|giùm|dùm|cho)\b"
# "và / rồi / and" continue a request only in a sentence that opens with one.
MUSIC_AND = r"(?:^|\W)(?:và|rồi|sau đó|and|then)\s+$"
MUSIC_OPENS = (
    rf"\s*(?:hãy|giúp|nhờ|cho|bạn|xin|(?:tôi|mình|em)\s+(?:muốn|cần|nhờ)|please|can you|could you|"
    rf"{CREATE_VERB}|{MUSIC_VERB}|{CONVERT_VERB}|vẽ|tóm tắt|tìm|kể|gợi ý|đọc|dịch|phân tích|"
    r"draw|read|find|search|summari[sz]e|translate|tell)\b"
)
# The rest of the sentence asks about songs, or wants the words in a file or on paper.
MUSIC_QUESTION = (
    r"có\s(?!.*\bđược không\b).{0,60}\skhông(?=\W*$)|cần (?:học|biết)|"
    r"hay (?:quá(?! trời)|lắm|thật|ghê)|từ đâu|ở đâu|thế nào|ra sao|như nào|bao nhiêu tiền|bao lâu thì|mất bao|cần (?:những )?gì|"
    r"(?:phần mềm|app|ứng dụng|web|trang|công cụ|năm|lúc|khi|người|ai|ca khúc|bài hát|bản nhạc)\s+"
    r"nào(?!\s+(?:cũng|đó))|của ai|là gì|where (?:do|should|can)|how (?:do|should|much|long|to)|"
    r"which (?:app|tool|software)|what (?:is|are|do|should)"
)
# After these the words are the topic or the title: "về nỗi nhớ không biết em ở đâu".
MUSIC_TOPIC = r"về|kể|tên|about|called|named|titled"
MUSIC_TO_FILE = (
    r"(?:ra|vào|sang|thành|dạng|bằng|trong|in|into|to|as)\s+"
    r"(?:(?:một|1|a|an|the|file|tệp|bản|dạng|định dạng)\s+)*"
    r"(?:word|docx?|excel|xlsx|pdf|markdown|md|csv|txt|powerpoint|pptx|slides?|văn bản|google docs?)"
)
# "cần một bài nhạc nền cho video": wanting one counts when its use or topic follows.
MUSIC_WANT = (
    rf"(?:cho (?:tôi|mình|em|tớ|anh|chị)|xin|cần|muốn(?:\s+có)?)\s+(?:(?:một|1|có)\s+)*"
    rf"(?:{MUSIC_NOUN_VI})(?!{MUSIC_NOT_AFTER_VI})"
    r"(?=\s+(?:nền|hiệu|không lời|về|nói về|tặng|dành cho|cho|chúc|mừng|để|dài|vui|buồn|nhẹ|"
    r"\d+\s*(?:giây|phút|s)))"
    r"(?!.*(?:\bhay\b|nổi tiếng|để nghe|của|gợi ý))|"
    rf"giúp (?:tôi|mình|em)\s+(?:một|1)\s+(?:{MUSIC_NOUN_VI})(?!{MUSIC_NOT_AFTER_VI})"
    r"(?!.*(?:\bhay\b|nổi tiếng|để nghe|của|gợi ý))|"
    rf"(?:i want|i need|i'd like|give me)\s+(?:a|an|some)\s+(?:\w+\s+){{0,2}}"
    rf"(?:{MUSIC_NOUN_EN})(?=\s+(?:about|for|with)\b)"
)
# Setting words to music, or changing a song: "biến bài thơ này thành bài hát", "đổi bài hát vừa
# rồi sang giọng nữ".
MUSIC_SET = (
    r"hát\s+(?:(?:cho|tặng)\s+(?:tôi|mình|em|tớ|anh|chị|bọn mình|chúng tôi)\s+)?(?:nghe\s+)?"
    r"(?:một|1)\s+(?:bài|khúc)(?=\s*(?:$|[,.!?])|\s+(?:hát|nhạc|ca|ru|về|nói về|tặng|cho|vui|"
    r"buồn|nhẹ|đi|nhé|nha|với|được không)\b)(?!.*(?:của|nổi tiếng|\bhay\b))|"
    r"(?:compose|write|make|create|generate|play)\s+(?:me\s+)?an?\s+(?:[\w'-]+\s+){0,4}"
    r"(?:music|musical|piano|guitar|violin|cello|flute|orchestral)\s+piece|"
    rf"phổ nhạc|(?:biến|chuyển|đổi)\s+(?:[\w]+\s+){{1,8}}thành\s+(?:(?:một|1)\s+)?"
    rf"(?:{MUSIC_NOUN_VI})(?!{MUSIC_NOT_AFTER_VI})|"
    r"(?:chuyển|đổi)\s+(?:bài hát|bài nhạc|ca khúc|bản nhạc)(?:\s+\w+){0,3}\s+(?:sang|thành)\s+"
    r"(?:giọng|nhạc|thể loại|phong cách|nhịp)|"
    rf"(?:turn|make|set)\s+(?:[\w']+\s+){{1,6}}(?:in)?to\s+(?:a\s+|an\s+)?(?:\w+\s+)?"
    rf"(?:{MUSIC_NOUN_EN})(?!{LETTER}){MUSIC_AFTER_EN}"
)
# "Một bài hát về mẹ, viết giúp mình nhé": the song comes before the verb.
MUSIC_BEFORE_VERB = (
    rf"(?:một|1)\s+(?:{MUSIC_NOUN_VI})(?!{MUSIC_NOT_AFTER_VI}).*?\b(?:tạo|làm|viết|sáng tác|soạn)\s+"
    r"(?:giúp|hộ|giùm|dùm|cho)(?:\s+(?:tôi|mình|em|tớ|anh|chị))?"
    r"(?:\s+(?:nhé|nha|nhá|với|đi|luôn|ngay|ạ|được không))*\s*[.!?]*\s*$"
)
_MUSIC_VI = re.compile(
    rf"(?<!{LETTER})(?P<verb>{MUSIC_VERB})(?P<again>\s+lại)?"
    rf"(?:\s+(?:{MUSIC_RECEIVER}|{MUSIC_FILLER_VI})(?!{LETTER})){{0,6}}"
    rf"\s+(?P<noun>{MUSIC_NOUN_VI})(?!{LETTER})(?!{MUSIC_NOT_AFTER_VI}(?!{LETTER}))",
    re.IGNORECASE,
)
_MUSIC_SET = re.compile(
    rf"(?<!{LETTER})(?P<verb>{MUSIC_SET})(?P<again>)(?P<noun>)(?!{LETTER})",
    re.IGNORECASE,
)
_MUSIC_EN = re.compile(
    rf"(?<!{LETTER})(?P<verb>{MUSIC_VERB}|sing)(?P<again>)"
    rf"(?:\s+(?:{MUSIC_FILLER_EN})(?!{LETTER})){{0,4}}"
    rf"(?:\s+(?!(?:{MUSIC_BLOCK_EN})(?!{LETTER}))[\w'-]+){{0,3}}"
    rf"\s+(?P<noun>{MUSIC_NOUN_EN})(?!{LETTER}){MUSIC_AFTER_EN}",
    re.IGNORECASE,
)
_MUSIC_WANT = re.compile(rf"(?<!{LETTER})(?:{MUSIC_WANT})", re.IGNORECASE)
_MUSIC_BEFORE_VERB = re.compile(rf"^\W*(?:{MUSIC_BEFORE_VERB})", re.IGNORECASE)
_MUSIC_LEAD = re.compile(MUSIC_LEAD, re.IGNORECASE)
_MUSIC_PERSON = re.compile(MUSIC_PERSON, re.IGNORECASE)
_MUSIC_HELP = re.compile(MUSIC_HELP, re.IGNORECASE)
_MUSIC_AND = re.compile(MUSIC_AND, re.IGNORECASE)
_MUSIC_OPENS = re.compile(MUSIC_OPENS, re.IGNORECASE)
_MUSIC_QUESTION = re.compile(_word(MUSIC_QUESTION), re.IGNORECASE)
_MUSIC_TO_FILE = re.compile(_word(MUSIC_TO_FILE), re.IGNORECASE)
_MUSIC_TOPIC = re.compile(_word(MUSIC_TOPIC), re.IGNORECASE)
_MUSIC_WORDS = re.compile(
    _word(r"lời|lyrics?|words|rồi|lưu|dùng|chèn|then|save|use"), re.IGNORECASE
)
_MUSIC_QUOTE = re.compile(r"\"[^\"\n]*\"|“[^“”\n]*”|«[^«»\n]*»")
# A second thing asked for after the song: "... và một file Word", "... có lời ra file Word";
# not a file the song is used in, "dùng trong slide".
_MUSIC_JOINER = re.compile(
    rf"[,;]|{_word('và|cùng|kèm|rồi|and|plus')}|"
    rf"(?<!dùng )(?<!chèn )(?<!use ){_word(MUSIC_TO_FILE)}",
    re.IGNORECASE,
)
# A song named after another thing under one verb: "tạo ảnh hoàng hôn và một bài hát về hoàng
# hôn". Without "một" it must follow closely ("tạo ảnh bìa và bài hát"): in "tạo file Excel
# danh sách ca sĩ và bài hát" it is what the file holds.
_MUSIC_SECOND = re.compile(
    rf"(?:{_word('và|cùng|kèm|and|plus')}|,)\s+(?:thêm\s+)?(?:(?P<one>(?:một|1)\s+)?"
    rf"(?:{MUSIC_NOUN_VI})(?!{LETTER})(?!{MUSIC_NOT_AFTER_VI}(?!{LETTER}))|"
    rf"(?P<a>an?|one)\s+(?:[\w'-]+\s+){{0,2}}?(?:{MUSIC_NOUN_EN})(?!{LETTER}){MUSIC_AFTER_EN})",
    re.IGNORECASE,
)
SECOND_WORDS = 4
# The song block the host ends an answer with (music_tool.host_text): "**title** (1 phút 30
# giây)", a note about the length, the lyrics. "**Khởi động** (5 phút)" in a plan is none.
_SONG_BLOCK = re.compile(
    r"^\*\*.+\*\* \((?:\d+ phút(?: \d+ giây)?|\d+ giây)\)"
    r"(?:\n+Bạn muốn bài dài .+)?(?:\n+Lời bài hát:\n[\s\S]+)?\s*\Z",
    re.MULTILINE,
)
# A request names its song early; a longer sentence is only read this far.
MUSIC_SENTENCE_CHARS = 1000


def _opens_music(sentence, match, offered):
    """Whether the verb of ``match`` is told to the assistant, not said about someone."""
    before = sentence[: match.start()]
    if offered or _ends_before(_MUSIC_LEAD, sentence, match.start()):
        return True
    if _MUSIC_PERSON.search(before):
        return bool(_MUSIC_HELP.match(sentence, match.end("verb")))
    return bool(_MUSIC_AND.search(before) and _MUSIC_OPENS.match(before))


def _music_span(sentence, offered=False):
    """(start, end of the verb, end) of the words that ask for a new song, or None.

    The verb ends at the start where the request has none of its own.
    """
    # "cách" in "phong cách" (style) is no how-to.
    told = sentence.replace("phong cách", "phong kiểu")
    found = _MUSIC_BEFORE_VERB.match(sentence) or _MUSIC_WANT.search(sentence)
    if found and not _requested(told, found.start()):
        found = None
    verb = found.start() if found else 0
    if found is None:
        for pattern in (_MUSIC_VI, _MUSIC_SET, _MUSIC_EN):
            for match in pattern.finditer(sentence):
                if (
                    _requested(told, match.start())
                    and _opens_music(sentence, match, offered)
                    # "tạo bài hát này" names an existing song; "làm lại bài hát này" a new one.
                    and (
                        match["again"]
                        or not match["noun"]
                        or not _EXISTING_AFTER.match(sentence, match.end())
                    )
                ):
                    found = match
                    verb = match.end("verb") if match["noun"] else match.start()
                    break
            if found:
                break
    if found is None:
        return None
    rest = _MUSIC_QUOTE.sub(" ", sentence[found.end() :])
    topic = _MUSIC_TOPIC.search(rest)
    if _MUSIC_QUESTION.search(rest[: topic.start()] if topic else rest):
        return None
    to_file = _MUSIC_TO_FILE.search(rest)
    if to_file and not _MUSIC_WORDS.search(rest, 0, to_file.start()):
        return None
    return found.start(), verb, found.end()


def _music_second(sentence):
    """Whether a request for another kind also names a song after a joiner."""
    return any(
        (
            match["one"]
            or match["a"]
            or len(sentence[: match.start()].split()) <= SECOND_WORDS
        )
        and not _MUSIC_QUESTION.search(sentence, match.end())
        and creation_intent(sentence[: match.start()])
        for match in _MUSIC_SECOND.finditer(sentence)
    )


def split_song(text):
    """(the words of an answer, the song block the host wrote after them or "")."""
    song = _SONG_BLOCK.search(text)
    return (text[: song.start()], text[song.start() :]) if song else (text, "")


def music_intent(text, previous=None):
    """Return (whether the message asks for a new song, the message without those words).

    The second value lets the caller read the other kinds: in "tạo bài nhạc cho ảnh cưới" no
    picture is asked for, while "tạo bài hát về mẹ và một file Word" keeps "tạo và một file
    Word". A short agreeing reply counts when ``previous`` offered a song.
    """
    if not isinstance(text, str) or not text.strip():
        return False, text
    normalized = _normalize(text)
    asked, lines = False, []
    for line in normalized.splitlines():
        line = with_music_accents(line)
        kept, position = [], 0
        for sentence in _SENTENCE.finditer(line):
            span = _music_span(sentence[0][:MUSIC_SENTENCE_CHARS])
            if span:
                asked = True
                start, verb, end = (sentence.start() + place for place in span)
                joiner = _MUSIC_JOINER.search(line, end, sentence.end())
                kept.append(line[position : verb if joiner else start] + " ")
                # A comma before the next verbless thing would hide it from its verb.
                position = (
                    end
                    if joiner is None
                    else joiner.end()
                    if joiner[0] in ",;"
                    else joiner.start()
                )
            elif _music_second(sentence[0][:MUSIC_SENTENCE_CHARS]):
                asked = True
        lines.append("".join(kept) + line[position:])
    if asked:
        return True, "\n".join(lines)
    if isinstance(previous, str) and (_agrees(normalized) or says_yes(normalized)):
        tail = _normalize(previous)[-OFFER_CHARS:]
        asked = any(
            _OFFER.search(sentence) and _music_span(sentence, offered=True)
            for sentence in _SENTENCE.findall(tail)
        )
    return asked, text


# Explicit memory requests (ADR-203 §16). The catalog offers memory.remember beyond the
# measured cap only when the user's own latest message asks the assistant to remember
# something. Like creation intent this only narrows: the model still decides, and the tool
# keeps its effect W, so a call still stops with approval_required. This is a heuristic:
# questions, recall, reported speech and quoted or translated text are refused, and a miss
# costs one rephrase, but an instruction for the current answer ("Hãy nhớ trả lời ngắn")
# still counts.
# "Lần sau / lần tới / về sau / mai mốt" open a standing request too (ADR-207 Amendment
# 2026-12-17): "Lần sau nhớ tự chọn skill nhé".
MEMORY_LEAD = (
    r"(?:(?:từ giờ|từ nay|từ bây giờ|sau này|lần sau|lần tới|về sau|mai mốt|ok|okay|vậy|"
    r"bạn|cậu)[,\s]+)*"
)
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
# A standing instruction at the start of a sentence (ADR-207 Amendment 2026-12-17): "Nhớ phải
# tự chọn skill", "Nhớ là phải ...", "Nhớ đừng dùng tiếng Anh", "Nhớ luôn luôn trả lời ngắn",
# "Lần sau nhớ tự chọn skill nhé", "Nhớ luôn trả lời bằng tiếng Việt". "tự" and "luôn" are
# also ordinary words after "nhớ" ("Nhớ tự nhiên quá", "Nhớ luôn rồi", "Nhớ tự hồi đó",
# "Nhớ luôn cả tên nó"), so those two count only before a word that is not one of
# MEMORY_STANDING_NOT. A timed one-off ("Nhớ phải gọi mẹ lúc 8 giờ tối nay") is a note to
# self, not a request to the assistant, and never counts (memory_timed). The regex only
# finds the opening; _standing then asks for an instruction after the standing word.
MEMORY_STANDING_NOT = r"nhiên|dưng|hồi|lúc|khi|bao|nãy|đó|rồi|cả|mà|ấy|á"
# Closing particles and question tags. Once they are dropped from the end, at least
# MEMORY_STANDING_WORDS words must remain: "Nhớ luôn nhé", "Nhớ phải hông", "Nhớ đừng quên"
# and "Nhớ phải rồi" leave nothing to keep (review 2026-12-17).
MEMORY_STANDING_PARTICLES = frozenset(
    "nhé nha nhá nhen nhe nghen hen đi nữa hông không à ạ ha hả chăng nhỉ chứ rồi đấy "
    "thôi".split()
)
MEMORY_STANDING_WORDS = 2
# A tag right after the standing word ends the request ("Nhớ phải hông, ...", "Nhớ phải
# rồi mới ..."); "đi" is left out here because it also starts an instruction ("Nhớ phải
# đi ngủ sớm").
MEMORY_STANDING_TAGS = frozenset(
    "nhé nha nhá hông không à ạ ha hả chăng nhỉ chứ rồi".split()
)
# After "luôn" ("also"), a determiner or a noun names more to recall, not an instruction:
# "Nhớ luôn cái đó", "Nhớ luôn tên tôi là An".
MEMORY_ALSO_NOT = frozenset(
    "cái vụ chuyện mấy điều việc tên những các người số chỗ bài file tệp".split()
)
# A thing pointed at ("file đó", "cái này") makes the sentence a task for now, not a
# standing instruction: "Nhớ phải tự chọn skill rồi sửa file đó cho tôi". These words
# count anywhere after the standing word, so "Nhớ luôn cái đó" and "Nhớ luôn này" fail
# here too.
MEMORY_STANDING_DEICTIC = frozenset("này đó kia nãy".split())
MEMORY_STANDING = (
    rf"^\s*{MEMORY_LEAD}nhớ\s+(?:là\s+)?(?:phải|đừng|luôn\s+luôn)(?!{LETTER})(?=\s+{LETTER})|"
    rf"^\s*{MEMORY_LEAD}nhớ\s+(?:tự|luôn)(?!{LETTER})"
    rf"(?!\s+(?:{MEMORY_STANDING_NOT})(?!{LETTER}))(?=\s+{LETTER})"
)
# A time of day or a day relative to now makes a request a one-off, not something to keep:
# "tối nay", "ngày mai", "tuần sau", "tonight", "tomorrow". A clock time ("lúc 8 giờ", "9h",
# "8:30", "at 7pm") does too, unless a habit word says it recurs ("mình thường dậy lúc 6h").
# "Lần sau", "lần tới", "từ giờ" and "mai mốt" open a standing request and are not times.
MEMORY_NUMBER = (
    r"\d{1,3}|một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười(?: một| hai| lăm)?|vài|nửa|"
    r"mươi|hai mươi|ba mươi"
)
MEMORY_SPAN = r"giây|phút|giờ|tiếng|ngày|tuần|tháng|năm"
MEMORY_WEEKDAY = r"thứ (?:hai|ba|tư|năm|sáu|bảy|[2-7])|chủ nhật"
MEMORY_TIME_DAY = (
    r"(?:hôm|tối|sáng|chiều|trưa|đêm|bữa) nay|(?:ngày|sáng|trưa|chiều|tối|đêm) mai|"
    r"ngày kia|(?:tuần|tháng) (?:này|sau|tới)|năm (?:nay|sau|tới)|cuối tuần (?:này|sau|tới)|"
    rf"(?:lát|chút|tí|tẹo) nữa|(?:{MEMORY_WEEKDAY}) (?:này|sau|tới)|"
    # "sau 30 phút nữa", "2 tiếng nữa": a span from now.
    rf"(?:{MEMORY_NUMBER}) (?:{MEMORY_SPAN}) nữa|"
    r"today|tonight|tomorrow|this (?:morning|afternoon|evening|weekend|week|month)|"
    r"next (?:week|month|year|monday|tuesday|wednesday|thursday|friday|saturday|sunday)|"
    r"later today|in \d{1,3} (?:minutes?|hours?|days?|weeks?)"
)
# A clock time, a date or a weekday is a one-off unless a habit word says it recurs:
# "lúc 8 giờ", "lúc tám giờ tối", "9h", "8:30", "at 7pm", "trước ngày 20/12", "25/12",
# "mùng 5", "thứ 6", "vào thứ Hai", "sau 30 phút", "on Friday".
MEMORY_TIME_CLOCK = (
    r"lúc \d{1,2}|\d{1,2} ?(?:giờ|h)(?: ?\d{1,2})?|\d{1,2}:\d{2}|\d{1,2} ?(?:am|pm)|"
    r"at \d{1,2}|"
    r"(?:lúc )?(?:một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười(?: một| hai)?) giờ"
    r"(?: (?:sáng|trưa|chiều|tối|đêm|rưỡi|kém))|"
    r"lúc (?:một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười(?: một| hai)?) giờ|"
    r"\d{1,2}/\d{1,2}(?:/\d{2,4})?|(?:ngày|mùng|mồng) \d{1,2}(?!\d)(?! ?lần)|"
    rf"{MEMORY_WEEKDAY}|(?:sau|trong) (?:{MEMORY_NUMBER}) (?:{MEMORY_SPAN})|"
    r"(?:on|by) (?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
)
# "hay" is left out: it is also "or" ("lúc 8 giờ hay 9 giờ"), and a miss here only keeps
# a habit from being saved.
MEMORY_HABIT = (
    r"thường|thường xuyên|luôn|mỗi|hằng|hàng ngày|hàng tuần|hàng tháng|hàng năm|usually|"
    r"always|every|daily|weekly|monthly|often"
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
MEMORY_TAIL_KEYWORD = (
    r"không|chưa|chứ|hả|nhỉ|ko|gì|đâu|ai|nào|mấy|chi|bao nhiêu|"
    r"bao giờ|bao lâu|thế nào|ra sao|(?<!ngôi )sao|what|where|who|whom|whose|which|why|how|"
    r"when"
)
MEMORY_TAIL_WORD = r"vậy|thế|ạ|à|hả|đấy|đó|nhỉ|bạn|ơi"
MEMORY_TAIL = (
    rf"(?<!{LETTER})(?:{MEMORY_TAIL_KEYWORD})(?:\s+(?:{MEMORY_TAIL_WORD}))*[\s.!]*$"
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
_MEMORY_STANDING = re.compile(MEMORY_STANDING, re.IGNORECASE)
_WORDS = re.compile(rf"{LETTER}+")
_MEMORY_TIME_DAY = re.compile(_word(MEMORY_TIME_DAY), re.IGNORECASE)
_MEMORY_TIME_CLOCK = re.compile(_word(MEMORY_TIME_CLOCK), re.IGNORECASE)
_MEMORY_HABIT = re.compile(_word(MEMORY_HABIT), re.IGNORECASE)
_MEMORY_QUESTION = re.compile(_word(MEMORY_QUESTION), re.IGNORECASE)
_MEMORY_TAIL = re.compile(MEMORY_TAIL, re.IGNORECASE)
_MEMORY_TAIL_KEYWORD_END = re.compile(
    rf"(?<!{LETTER})(?:{MEMORY_TAIL_KEYWORD})\Z", re.IGNORECASE
)
_MEMORY_TAIL_KEYWORD_LENGTH = max(len(word) for word in MEMORY_TAIL_KEYWORD.split("|"))
_MEMORY_TAIL_WORD = re.compile(rf"(?:{MEMORY_TAIL_WORD})", re.IGNORECASE)


def _ends_as_question(sentence):
    """Whether MEMORY_TAIL matches the sentence, read backwards from its end in linear time.

    Searching the regex restarts at every question word and walks every tail word after it,
    which is quadratic on "hả hả hả ... x". Keywords and tail words end with a letter, so a
    match ends where the trailing spaces, dots and exclamation marks begin; from there, each
    step either finds a keyword ending at that point or drops one tail word and its spaces.
    """
    end = len(sentence)
    while end and (sentence[end - 1].isspace() or sentence[end - 1] in ".!"):
        end -= 1
    while end:
        start = max(0, end - _MEMORY_TAIL_KEYWORD_LENGTH - len("ngôi "))
        if _MEMORY_TAIL_KEYWORD_END.search(sentence, start, end):
            return True
        word = end
        while word and not sentence[word - 1].isspace():
            word -= 1
        if not word or not _MEMORY_TAIL_WORD.fullmatch(sentence, word, end):
            return False
        end = word
        while end and sentence[end - 1].isspace():
            end -= 1
    return False


_MEMORY_TEXT_BEFORE = re.compile(_word(MEMORY_TEXT_BEFORE), re.IGNORECASE)
_MEMORY_TEXT_ANYWHERE = re.compile(_word(MEMORY_TEXT_ANYWHERE), re.IGNORECASE)
_MEMORY_REPORTED = re.compile(rf"(?<!{LETTER})(?:{MEMORY_REPORTED})", re.IGNORECASE)
_MEMORY_ADDRESS = re.compile(MEMORY_ADDRESS, re.IGNORECASE)
_QUOTED = re.compile(QUOTED)


def memory_timed(text):
    """True when the text names a time relative to now or a one-off clock time."""
    if not isinstance(text, str):
        return False
    value = " ".join(unicodedata.normalize("NFC", text).split())
    if _MEMORY_TIME_DAY.search(value):
        return True
    return bool(_MEMORY_TIME_CLOCK.search(value)) and not _MEMORY_HABIT.search(value)


def _standing(sentence):
    """Whether the sentence opens with a standing instruction that has something to keep."""
    match = _MEMORY_STANDING.match(sentence)
    if match is None:
        return False
    words = [word.lower() for word in _WORDS.findall(sentence, match.end())]
    # Checked before the particles go: a trailing "này/đó" may point at a thing ("sửa
    # file này"), and a miss here costs one rephrase.
    if any(word in MEMORY_STANDING_DEICTIC for word in words):
        return False
    while words and words[-1] in MEMORY_STANDING_PARTICLES:
        words.pop()
    if len(words) < MEMORY_STANDING_WORDS or words[0] in MEMORY_STANDING_TAGS:
        return False
    opening = sentence[: match.end()].lower().split()
    after_also = opening[-1] == "luôn" and opening[-2:] != ["luôn", "luôn"]
    return not (after_also and words[0] in MEMORY_ALSO_NOT)


def _asks_to_remember(sentence):
    if sentence.rstrip().endswith("?") or _ends_as_question(sentence):
        return False
    if _MEMORY_QUESTION.search(sentence) or _MEMORY_TEXT_ANYWHERE.search(sentence):
        return False
    if _MEMORY_START.search(sentence):
        return True
    if _standing(sentence) and not memory_timed(sentence):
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
    starts = _tokens(sentence)[0]
    if not starts or starts[0] >= start:
        return True
    return _ends_before(_MEMORY_ADDRESS, sentence, start)


# The request words that open a message asking to remember ("Hãy nhớ giúp mình: ...",
# "Please remember that ..."), removed so the host proposes only the fact itself. A pronoun is
# part of the request only after "giúp/hộ/giùm/dùm" ("Nhớ giúp tôi: ..."); after a bare "hãy
# nhớ" it starts the fact ("Hãy nhớ tôi là người Huế").
_MEMORY_LEAD_IN = re.compile(
    r"^\s*(?:(?:từ giờ|từ nay|từ bây giờ|sau này|lần sau|lần tới|về sau|mai mốt|ok|okay|vậy|"
    r"bạn ơi|cậu ơi|em ơi|bạn|cậu|please|pls|kindly|also|and|just|now|hey|so)[,\s]+)*"
    r"(?:(?:hãy\s+(?:ghi\s+)?nhớ|ghi\s+nhớ|nhớ|(?:làm ơn|vui lòng|nhờ bạn|nhờ|xin)\s+(?:hãy\s+)?"
    r"(?:ghi\s+)?nhớ)\s+(?:giúp|hộ|giùm|dùm)(?:\s+(?:mình|tôi|em|tớ|anh|chị|me))?"
    r"|hãy\s+(?:ghi\s+)?nhớ|ghi\s+nhớ|nhớ\s+rằng|nhớ\s+kỹ"
    # A standing instruction keeps its own first word: "Nhớ phải tự ..." -> "Phải tự ...".
    rf"|nhớ(?:\s+là)?(?=\s+(?:phải|đừng|luôn|tự)(?!{LETTER}))"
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
_MEMORY_PARTICLE_END = re.compile(
    rf"(?<={LETTER})\s+(?:nhé|nha|nhá|nhen)(?!{LETTER})\s*(?=[.!]*\s*$)", re.IGNORECASE
)
_SECOND_SENTENCE = re.compile(r"[.!?;](?:\s+|$)(?=\S)")
MEMORY_FACT_MAX = 2000


def memory_fact(text):
    """Return the fact a message asking only to remember gives, without its request words.

    Used when ``memory_intent`` is true and the model answered without calling
    ``memory.remember``; the host then saves it (with Undo), or proposes it in a tainted
    turn (ADR-207 §7.3).
    Returns None unless the whole message is one request to remember a fact (a single line,
    one sentence, the request words at its start or end), so a message that also asks for
    something else keeps the model's answer. A standing instruction with a time from now
    ("Nhớ phải gọi mẹ lúc 8 giờ tối nay") is a one-off, not a fact to keep, and gives None
    (memory_timed, ADR-207 Amendment 2026-12-17); the older request shapes keep their
    measured behaviour and leave timed reminders to memory_policy.reminder_request.
    """
    if not memory_intent(text):
        return None
    text = unicodedata.normalize("NFC", text).strip()
    if "\n" in text or len(text) > MEMORY_FACT_MAX:
        return None
    standing = _standing(text)
    if standing and memory_timed(text):
        return None
    lead = _MEMORY_LEAD_IN.match(text)
    if lead and lead.end() > 0:
        fact = text[lead.end() :].strip()
        if standing:
            # "Lần sau nhớ tự chọn skill nhé" -> "Tự chọn skill.": the closing particle is
            # part of the request, and the fact ends like one from the trailing form.
            fact = _MEMORY_PARTICLE_END.sub("", fact)
            if fact and fact[-1] not in ".!":
                fact += "."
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
# "tính từ/đến/tới/ra", "cộng với" and the other _CUED_COMPUTE cues count only with a quantity
# question on the same line (_QUANTITY_CUE: "bao nhiêu", "mấy", "how much/many"), so a year
# ("tính đến năm 2025") is not one. A number with a percent sign ("20% of 85", "giảm 20%")
# counts on its own. Every exclusion added after the first version gives way when the line
# carries a digit, a quantity question or data to read, since a message that gives the values
# almost always asks to compute with them.
# A number with at most four grouping or decimal separators ("1.200.000", "1,5"); the bound
# keeps a pasted run like "1,2,3,..." linear.
NUMBER = r"\d+(?:[.,]\d+){0,4}"
# An amount of money ("6 triệu", "600k", "1.200.000đ", "$120"). Only money makes "chia ... cho
# N" a division: "chia chương 2 thành 3 phần", "chia ổ cứng 500 GB" and "video 4K" do not.
MONEY = (
    rf"(?:[$€£]\s*{NUMBER}|{NUMBER}\s*(?:nghìn|ngàn|triệu|tr|tỷ|đ|đồng|usd|dollars?|euros?)"
    r"(?:\s+rưỡi)?|\d{2,}(?:[.,]\d+)?\s*k)"
)
# Operator words between two numbers, and * × ÷.
WORD_OPERATOR = (
    r"\s*(?:chia(?:\s+cho)?|trừ(?:\s+đi)?|nhân(?:\s+(?:với|cho))?|cộng(?:\s+(?:với|thêm))?"
    r"|times|plus|minus|divided\s+by|multiplied\s+by|[*×÷])\s*"
)
# "chia" that shares, parts or splits into groups, not divides ("chia se" is "chia sẻ" typed
# without marks).
CHIA_NOT = (
    r"sẻ|sẽ|se|xẻ|xe|tay|buồn|vui|ly|lìa|thành|làm|nhóm|theo|phe|cắt|rẽ|sớt|ngọt|bảng"
)
# A number the add rule reads: no comma inside, so "add 1,2,3" splits one way only.
ADDEND = r"[$€£]?\d+(?:\.\d+)?"
COMPUTE_WORDS = (
    r"tính(?!\s+(?:năng|cách|chất|từ|đến|tới|ra))"
    r"|tính\s+toán|tổng(?!\s+(?:hợp|quan|thống|kết|công\s+ty|giám\s+đốc|thể|cộng\s+đồng))"
    r"|cộng(?!\s+(?:đồng|hòa|hoà|sự|tác|với))|trung\s+bình|bình\s+quân|phần\s+trăm"
    r"|chênh\s+lệch|calculate|calculation|compute|re-?calculate|re-?compute|sums?|totals?"
    r"|add\s+up|tally\s+up|averages?|median"
    r"|percent(?:ages?)?|\d+(?:[.,]\d+)?\s*%|bao\s+nhiêu\s*%"
    # Arithmetic that is the whole line or the whole question: "1500 chia 12", "8 trừ 3 bằng
    # mấy", "What is 15 times 4?", "What's 100 - 37?", "1200 + 350 bằng bao nhiêu". Inside a
    # longer phrase "gạch 60 nhân 60" is a size, "16 chia 9" a ratio, "tỉ số 2 - 1" a score and
    # "1920×1080" a resolution.
    # A message that is only an expression: "15 + 27", "144 / 12 =".
    # "-" and "/" need spaces around them, so a date ("2024-12-04", "04/12/2026"), a phone
    # number ("0901-234-567") and "24/7" are not expressions.
    rf"|^\s*{NUMBER}(?:\s*[+*×÷]\s*{NUMBER}|\s+[-/x]\s+{NUMBER}){{1,8}}\s*[=?]?\s*$"
    rf"|^\s*{NUMBER}(?:{WORD_OPERATOR}){NUMBER}(?=\s*(?:$|[?!=]|bằng|là\s+(?:bao\s+nhiêu|mấy)"
    r"|được\s+(?:bao\s+nhiêu|mấy)|rồi|thì\s+(?:được|bằng|còn|ra)))"
    rf"|(?:what's|what\s+is|how\s+much\s+is|calculate|compute|work\s+out)\s+{NUMBER}"
    r"(?:\s+(?:squared|cubed)(?=\s*(?:$|[?.!]))"
    rf"|(?:(?:{WORD_OPERATOR}|\s*[+x]\s*|\s+[-/]\s+|(?<=\d{{3}})[-/]){NUMBER}){{1,8}}"
    r"(?:\s+(?:dollars?|euros?|usd|đồng))?(?=\s*(?:$|[?.!]|,\s*rounded)))"
    # "the difference between 1450 and 980", "how much more is 870 than 640", "the square root
    # of 529", "3/4 of 120".
    rf"|difference\s+between\s+[$€£]?{NUMBER}\s+and\s+[$€£]?{NUMBER}"
    r"(?=\s*(?:$|[?.!,]|dollars?|euros?|đồng|usd))"
    r"|how\s+much\s+(?:more|less|bigger|smaller|higher|lower|larger)\s+is\s+[$€£]?"
    rf"{NUMBER}\s+than\s+[$€£]?\d+"
    r"|(?:what's|what\s+is|calculate|compute|find|give\s+me)\s+(?:the\s+)?square\s+root\s+of"
    rf"\s+{NUMBER}(?=\s*(?:$|[?.!]))|\d+/\d+\s+of\s+(?![12]\d{{3}}(?!\d))[$€£]?\d+"
    rf"|{NUMBER}\s*[-+x/*×÷]\s*{NUMBER}\s*(?:=(?!\s*\d)|(?:bằng|là)\s+(?:bao\s+nhiêu|mấy))"
    # "Lấy doanh thu trừ đi chi phí", "lấy giá trong trang nhân 3 lên".
    r"|lấy\s+(?:\S+\s+){0,5}?(?:trừ\s+(?:đi|\d+)|chia\s+(?:cho|\d+)|nhân\s+(?:với|\d+)"
    r"|cộng\s+(?:với|thêm|\d+))"
    # "Chia 1500 cho 12", "chia (đều) hóa đơn 1,2 triệu cho 4 người", "chia 10 triệu ra làm 4
    # phần", "chia đôi tiền phòng 800k", "6 triệu chia cho 3 người", "600k chia 3".
    rf"|chia\s+{NUMBER}\s+cho\s+\d+"
    rf"|chia(?!\s+(?:{CHIA_NOT})(?!{LETTER}))\s+(?:đều\s+)?(?:[^\W\d_]+\s+){{0,3}}{MONEY}"
    r"(?:\s+[^\W\d_]+){0,3}\s+(?:cho|ra(?:\s+làm)?|làm|thành)\s+\d+"
    rf"|chia\s+(?:đôi|đều)\s+(?:[^\W\d_]+\s+){{0,3}}{MONEY}"
    rf"|{MONEY}\s+chia(?:\s+(?:đều\s+)?cho)?\s+\d+"
    # Splitting, dividing or subtracting money or numbers: "split $120 between 4 people",
    # "split 600 between 4 roommates", "$45 split 3 ways", "split the bill", "divide the bill
    # by 4", "subtract the discount from the price". "Split it between two paragraphs",
    # "divide the article by 2" and "split the amount column" edit text.
    rf"|split\s+(?:the\s+)?{MONEY}\s+(?:[^\W\d_]+\s+){{0,2}}(?:evenly\s+|equally\s+)?"
    r"(?:between|among)\s+(?:\d+|two|three|four|five|six|seven|eight|nine|ten)"
    rf"|split\s+{NUMBER}\s+in\s+(?:a\s+)?\d+:\d+"
    r"|divide\s+the\s+(?:bill|rent|cost|total|amount|check)(?:\s+of\s+[$€£]?[\d.,]+)?\s+(?:among"
    r"|between)\s+(?:\d+|two|three|four|five|six|seven|eight|nine|ten)"
    r"|difference\s+between\s+the\s+(?:highest|lowest|largest|smallest|maximum|minimum|biggest"
    r"|first|last)|tally\s+(?:up|the|these|all)"
    rf"|split\s+(?:{MONEY}|\d+(?:\.\d+)?)\s+(?:evenly\s+)?(?:between|among)\s+"
    r"(?:\d+|two|three|four|five|six|seven|eight|nine|ten)"
    rf"|split\s+{MONEY}\s+(?:[^\W\d_]+\s+){{1,2}}(?:between|among)\s+(?:\d+|two|three|four"
    r"|five|six|seven|eight|nine|ten)"
    r"|split\s+(?:it|this|that|the\s+(?:bill|check|cost|total|amount))\s+(?:evenly\s+"
    r"|equally\s+)?(?:between|among)\s+(?:\d+|two|three|four|five|six|seven|eight)\s+"
    r"(?:people|persons|of\s+us|friends|roommates|guests|colleagues)"
    rf"|(?:{MONEY}\s+split|split\s+{MONEY})\s+(?:\d+|two|three|four|five|six|seven|eight|nine"
    r"|ten)\s+ways"
    r"|split\s+the\s+(?:bill|check|rent)(?!\s+(?:column|clause|row|cell|field|line|paragraph"
    rf"|section|table|sheet|tab)s?(?!{LETTER}))"
    rf"|divide\s+(?:{MONEY}|{NUMBER}|the\s+(?:bill|check|total|cost|amount|rent))\s+by\s+\d+"
    rf"|multiply\s+(?:{MONEY}|\d+(?:\.\d+)?|the\s+(?:price|cost|amount|total|rate|quantity))"
    r"\s+by\s+\d+"
    # "multiply 12 and 8", "multiply it by 3", "multiply these two numbers: 23 and 17".
    rf"|multiply\s+(?:[$€£]?{NUMBER}|it|them|this|that|these(?:\s+two)?\s+numbers\s*:\s*{NUMBER}"
    r"|the\s+(?:price|cost|amount|total|result|value|sum|rate|quantity)(?:\s+\S+){0,3}?)\s+"
    r"(?:by|and|with|times)\s+[$€£]?\d+"
    # "mean and standard deviation of 4, 8, 15", "the mean salary in the CSV".
    r"|mean\s+and\s+(?:standard\s+deviation|median|mode|variance)\s+(?:of|for)\s+(?:[$€£]?\d+"
    r"|these|those|the\s+(?:values|numbers|scores|data|column))"
    rf"|(?:standard\s+deviation|variance)\s+of\s+(?:[$€£]?{NUMBER}\s*(?:,|and)\s*[$€£]?\d+"
    r"|these|those)"
    # A column named "mean score" is a name ("What does the mean score column … show?").
    rf"|mean\s+(?:(?!(?:columns?|rows?|fields?|headers?)(?!{LETTER}))[^\W\d_]+\s+){{0,4}}?"
    r"(?:in|from|across)\s+(?:the|this|these|my|our|attached)\s+(?:csv|data|file|sheet"
    r"|spreadsheet|table|logs?|results?|readings|measurements|values|numbers|figures)"
    rf"|subtract\s+(?:{MONEY}|{NUMBER}|the\s+(?:discount|tax|fee|cost|deposit|tip))\s+from"
    # "Nhân 45 với 12", "Trừ chi phí khỏi doanh thu".
    rf"|^\s*(?:nhân|cộng|trừ|chia)\s+{NUMBER}\s+(?:với|cho|và|đi|khỏi)\s+{NUMBER}"
    r"|trừ\s+(?:chi\s+phí|thuế|phí|tiền|giảm\s+giá|chiết\s+khấu|tạm\s+ứng|\d+\S*)\s+"
    r"(?:[^\W\d_]+\s+){0,2}?khỏi"
    # "the mean of 10, 20 and 30"; "the mean of this word" (meaning), "the mean of the data"
    # (a definition), "in the mean time" (meanwhile) and "Greenwich Mean Time" are not averages.
    r"|(?<!in\sthe\s)(?<!greenwich\s)mean\s+of\s+(?:[$€£]?\d+|the\s+(?:values|numbers|scores"
    r"|prices|column|row|ratings|grades|salaries|temperatures|measurements)|(?:these|those"
    r"|all(?:\s+the)?)\s+(?:values|numbers|scores|prices|rows|entries|results|ratings|grades"
    r"|measurements))"
    # "add 15 and 27 (for me)", "add 15, 27 and 30 together"; "add 3 bullet points" and "add
    # 10 to 15 keywords" edit.
    rf"|add\s+{ADDEND}(?:(?:\s*,\s*|\s+(?:and|plus|to)\s+|\s*\+\s*){ADDEND}){{1,6}}"
    r"(?=\s*(?:$|[?.!;)]|together|then|for\s+(?:me|us)|please))"
    r"|add\s+(?:these|those|them|it\s+all|all\s+of\s+(?:these|them|it))\s+up"
    rf"|add\s+(?:these|those|the\s+following)(?:\s+numbers)?\s*:\s*{ADDEND}(?:\s*,\s*|\s+and\s+)"
    rf"{ADDEND}"
)
_COMPUTE = re.compile(rf"(?<!{LETTER})(?:{COMPUTE_WORDS})(?!{LETTER})", re.IGNORECASE)
# "Tính đến cuối năm thì lãi bao nhiêu?" asks to compute; "tính đến nay" (as of now) does not,
# unless the line gives values ("Tính đến nay đã bao nhiêu ngày kể từ 1/1/2026?", _AS_OF_NOW).
_CUED_COMPUTE = re.compile(
    rf"(?<!{LETTER})(?:tính\s+(?:từ|ra|(?:đến|tới)(?!\s+(?:nay|hiện\s+nay)(?!{LETTER}))"
    r"(?!\s+(?:năm\s+)?\d{4}\s*,[^\d\n]*$))"
    r"|cộng\s+với"
    # "Chia ra mỗi người bao nhiêu?", "chia đều thì mỗi người bao nhiêu?"; "chia đều thành mấy
    # chương" groups.
    r"|chia\s+(?:(?:đều\s+)?(?:ra\s+|cho\s+)?mỗi\s+người|đều(?!\s+(?:thành|làm|ra\s+(?:thành"
    r"|làm|mấy|bao))))"
    # "Giá này nhân 3 là bao nhiêu?"; "gạch 60 nhân 60" is a size.
    r"|(?<!\d\s)nhân\s+(?:với|cho|\d+)"
    r"|gấp\s+(?:đôi|\d+(?:[.,]\d+)?\s*lần|(?:ba|bốn|năm|mấy|bao\s+nhiêu)\s+lần)"
    # "Doanh thu trừ chi phí bằng bao nhiêu?"; "Trừ Chủ nhật, … mấy giờ?" and "trừ khi" except.
    r"|(?<!giảm\s)trừ(?=\s+(?:đi|\d+|thuế|phí|chi\s+phí|tiền|lương|bảo\s+hiểm|chiết\s+khấu"
    r"|giảm\s+giá|khấu\s+hao|vốn|nợ|cọc|lãi|doanh\s+thu|giá|số|khoản|hoa\s+hồng|thu\s+nhập"
    rf"|phụ\s+cấp|tạm\s+ứng)(?!{LETTER}))"
    rf"|split(?:\s+\S+){{0,2}}?\s+evenly)(?!{LETTER})",
    re.IGNORECASE,
)
_AS_OF_NOW = re.compile(
    rf"(?<!{LETTER})tính\s+(?:đến|tới)\s+(?:nay|hiện\s+nay)(?!{LETTER})", re.IGNORECASE
)
# "Chi phí quý 2 nhiều hơn quý 1 bao nhiêu?" asks a difference; "Có bao nhiêu người cao hơn
# 1m8?" counts, so the quantity question must come after the comparison.
_COMPARISON = re.compile(
    rf"(?<!{LETTER})(?:nhiều|cao|thấp|ít|lớn|nhỏ|đắt|rẻ|tăng|giảm|lâu|xa)\s+hơn(?!{LETTER})",
    re.IGNORECASE,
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
# The named groups below are decided in _strip_noun from the rest of the line.
_MACHINE = re.compile(
    rf"(?<!{LETTER})(?:"
    r"(?:máy\s+(?:vi\s+)?|bảng\s+|thuộc\s+|giới\s+|cá\s+|dự\s+|định\s+|đặc\s+|bản\s+|vi\s+)tính"
    r"(?!\s+(?:bao\s+nhiêu|toán|giúp|hộ|tiền|ra|thử|lại|hết|được|tổng|chi\s+phí|ngân\s+sách|\d))"
    # "Rename the total column", "sort the table by the average row" edit a table.
    # The new name of a renamed column ("… to Grand Total") is a name, too.
    r"|rename\s+the\s+(?:total|average|sum|mean|percent(?:age)?)\s+(?:columns?|rows?|cells?"
    r"|fields?|headers?|lines?|variables?)(?:\s+to\s+(?:[^\W\d_]+\s+){0,2}[^\W\d_]+)?"
    r"|(?:sort(?:\s+[^\W\d_]+){0,3}?\s+by|delete|remove|hide|move|bold|highlight|format|make"
    r"|style|align|colou?r|filter(?:\s+[^\W\d_]+){0,3}?\s+by|freeze|resize|change\s+the"
    r"\s+(?:header|name|title|label)\s+of)\s+the\s+(?:totals?|average|sum|mean|percent(?:age)?)"
    r"\s+(?:columns?|rows?|cells?|fields?|headers?|lines?)"
    r"|bold\s+the\s+totals?|the\s+totals?\s+(?:section|chapter|heading)"
    # Progress and effort, not a percentage: "50% done", "give 110% effort".
    r"|\d+\s*%\s+(?:done|complete|finished|through|effort)|giving\s+(?:it\s+)?100\s*(?:%|percent)"
    r"|in\s+total\s+honesty"
    # "What does N/A mean", "what does SUM do": a meaning, not an average.
    r"|what\s+does\s+(?:\S+\s+){0,4}?(?:mean|do|stand\s+for)"
    # "I'm going to calculate my taxes tomorrow" plans a calculation for later.
    r"|(?:going\s+to|gonna|plan\s+to|planning\s+to)\s+(?:calculate|compute)(?=\s+my\s)"
    # Certainty, not a percentage: "100% sure", "a hundred percent", "chắc chắn 100%".
    r"|100\s*(?:%|percent)\s+(?:sure|certain|convinced|confident|positive|serious|honest)"
    r"|(?:a\s+)?hundred\s+percent|(?:chắc(?:\s+chắn)?|đồng\s+ý|tin)\s+100\s*%"
    r"|100\s*%\s+(?:chắc|đồng\s+ý|tin)|percent-[^\W\d_]+|in\s+sum(?=\s*,)"
    r"|compute\s+(?:shaders?|capabilit(?:y|ies)|savings\s+plans?|kernels?)"
    r"|sum\s+(?:it|this|that|things|everything)(?:\s+all)?\s+up(?=\s+in\s+(?:\d+|a\s+few|one"
    r"|two|three|four|five)\s+(?:bullets?|sentences?|words|lines|paragraphs?|points)(?!\S))"
    # "Mình đang tính mua xe" (intend), "có tính vào tổng không" (include), "tính khả thi"
    # and "tính toán lượng tử" (names), kept when the line gives values or asks a quantity.
    r"|(?P<named>(?:(?:mình|tôi|em|anh|chị|bạn|tớ|cậu|ông|bà|đang|có|định|cũng|vẫn)\s+)"
    r"tính\s+(?:nghỉ|mua|đi(?=\s+[^\W\d_])|bán|chuyển(?!\s+đổi)|học(?!\s+phí)|cưới|thuê|xây"
    r"|mở|làm\s+gì|du\s+lịch"
    r"|sang|lấy\s+(?:vợ|chồng)|xin|thôi|bỏ|nhảy\s+việc)"
    r"|(?:có\s+)?tính\s+(?:cả\s+)?vào\s+tổng(?:\s+(?:tiền|cộng|số))?|tính\s+sao(?:\s+(?:giờ|đây))?"
    r"|(?:tính\s+(?:khả\s+thi|cấp\s+thiết|bảo\s+mật|ổn\s+định|thẩm\s+mỹ|minh\s+bạch"
    r"|khách\s+quan|nhân\s+văn|thời\s+sự|hợp\s+pháp|hợp\s+lệ|an\s+toàn|bền\s+vững"
    r"|linh\s+hoạt|thực\s+tiễn|độc\s+lập|sáng\s+tạo|khoa\s+học|toàn\s+vẹn|nhất\s+quán)"
    r"|tính\s+toán\s+(?:lượng\s+tử|hiệu\s+năng\s+cao|đám\s+mây|phân\s+tán|song\s+song))"
    # "I'm a total beginner, explain the spreadsheet I uploaded": a person, not a total.
    r"|total\s+(?:beginners?|newbies?|noobs?|novices?|amateurs?|strangers?|nonsense|makeover"
    r"|failure|idiot|joke))"
    rf"|(?P<charge>tính)(?=\s+(?:phí|thuế|vat|tiền|lãi)(?!{LETTER}))"
    rf"|(?P<quality>tính)(?=\s+{LETTER})(?!\s+(?:{_TINH_REQUEST})(?!{LETTER}))"
    r"|(?P<topic>trung\s+bình\s+cộng)|(?P<level>trung\s+bình)"
    r"|tổng\s+(?:cục|bí\s+thư|thư\s+ký|đài|biên\s+tập|tuyển\s+cử|quát|liên\s+đoàn|lãnh\s+sự"
    r"|tham\s+mưu|tiến\s+công|tấn\s+công|khởi\s+nghĩa|đại\s+lý|kho|công\s+trình\s+sư"
    r"|động\s+viên)"
    r"|cộng\s+sản(?!\s+(?:lượng|phẩm|xuất))|(?P<resonance>cộng\s+hưởng)"
    r"|công\s+cộng(?!\s+(?:tiền|phụ\s+cấp|thưởng|lương|thêm|với|\d))"
    rf"|sum\s+up(?=\s*(?:$|[.,;:!?])|(?:\s+(?!(?:{_SUM_QUANTITY})(?!{LETTER})){LETTER}+){{0,3}}?"
    r"\s+(?:article|page|report|notes?|points?(?!\s+[^\W\d_]+\s+[^\W\d_]+\s+scored)|changes|meeting|discussion|findings|documents?"
    r"|doc|text|story|chapter|paper|book|video|thread|conversation|emails?|ideas|arguments|plot"
    r"|lesson|content|section|it|everything|in\s+[^\W\d_]+\s+(?:bullets?|sentences?|words|lines"
    rf"|paragraphs?))(?!{LETTER})(?!\s+(?:{_SUM_QUANTITY})(?!{LETTER})))"
    r"|sum\s+types?|total\s+(?:solar|lunar)\s+eclipses?|total\s+war|total\s+commander"
    r"|average\s+(?:person|people|reader)(?!\s+(?:rating|spend|spending|count|age|time|score"
    r"|income|salary|cost|revenue))"
    r"|compute\s+(?:engine|cloud)|compute-[^\W\d_]+"
    r"|(?P<noun>compute\s+(?:modules?|pricing|nodes?|resources?))"
    # Idioms, names, methods and topics, kept when the line gives values or asks a quantity:
    # "total beginner", "Total Recall", "sum it up", "above average", "an average day",
    # "percent sign", "cách tính lãi kép", "công thức tính diện tích", "phép cộng phân số",
    # "the total row".
    r"|(?P<guarded>total\s+(?:quality(?:\s+management)?|cost\s+of\s+ownership|functions?"
    r"|eclipses?|internal\s+reflection|recall(?!\s+(?:rates?|scores?|values?|at))|control"
    r"|freedom|disaster|mess|waste)|sum\s+(?:it|this|that|things|everything)(?:\s+all)?\s+up"
    r"|(?:large|small|huge|tidy|considerable|hefty|princely|vast|modest)\s+sums?\s+of\s+money"
    r"|on\s+average(?=\s*,?\s*(?:i|we|you|they|people|he|she|my|our)\s)"
    r"|compute\s+instances?"
    r"|(?:hàm|function)\s+(?:sum|average|sumif|averageif|count|total)|(?:sum|average|sumif"
    r"|averageif)\s+(?:function|formula)|(?:what|which)\s+formula"
    r"|(?:of|with|has)\s+average\s+(?:height|build|weight|intelligence|looks|size)"
    r"|formula\s+(?:to|for)\s+(?:calculate|compute|calculating|computing)"
    r"|average\s+american(?:'s|s)?"
    r"|average\s+(?:winter|summer|spring|autumn|fall|working|school|rainy|sunny|normal|typical)"
    r"\s+(?:day|week|morning|evening)"
    r"|lump\s+sums?|(?:above|below)\s+average|average\s+(?:day|joe|guy"
    r"|student|user|week|citizen|consumer|household|family)(?!\s+(?:rating|spend|spending"
    r"|count|age|time|score|income|salary|cost|revenue|size|number|hours?|minutes?|days?|grade"
    r"|bill|usage))|percent\s+(?:signs?|symbols?|encoding)|(?:cách|công\s+thức|phương\s+pháp"
    r"|quy\s+tắc)\s+tính(?!\s+(?:giúp|hộ|thử|ra|lại))|phép\s+(?:cộng|trừ|nhân|chia|tính)"
    r")|(?P<totalrow>the\s+total\s+(?:row|line|cell)s?(?!\s+(?:values?|amounts?|of)))"
    rf")(?!{LETTER})",
    re.IGNORECASE,
)
_QUALITY_CONTEXT = frozenset(
    "về của có các sự độ bảo đảm tăng giảm cao thấp nâng cường kém thiếu mất tới đến tra giá"
    " tính minh chứng tích cứu xét mạnh hiểu với biết nêu rõ bàn luận xét tắt tả bày thích cập".split()
)
_PRONOUNS = frozenset("bạn anh chị em mình tôi cậu ông bà cô chú tớ".split())
_REQUEST_AFTER = re.compile(
    r"\s+(?:\S+\s+){0,4}?(?:giúp|hộ|giùm|dùm)(?!\S)", re.IGNORECASE
)
_NOUN_CONTEXT = frozenset(
    "the a an our your their its of for on about this that cloud".split()
)
# "trung bình" right after one of these words describes a level or a category ("ở mức trung
# bình", "độ khó trung bình", "xếp loại trung bình", "rủi ro trung bình", "học lực trung
# bình"), kept only when the line gives values or asks a quantity.
_CATEGORY_CONTEXT = frozenset(
    "mức khó sinh loại cỡ hạng ở vừa thuộc xếp ro tiên lực khúc trên dưới tầm".split()
)
# After one of these it names a measure ("mức lương trung bình", "tuổi thọ trung bình"): a
# lookup unless the line also points at data to average ("giá trung bình trên trang này").
_MEASURE_CONTEXT = frozenset("thọ giá lương điểm độ nhập cao nặng".split())
# A number that is a value, not the number of a part ("chương 3", "mục 2.1", "trang 5").
NUMBERED_PART = (
    "chapter chapters section sections page pages part parts step steps chương mục trang phần"
    " bước bài câu slide slides line lines dòng quận phường lớp quý tầng kỳ đài hotline grade"
    " level".split()
)
_VALUE = re.compile("".join(rf"(?<!{part}\s)" for part in NUMBERED_PART) + r"(?<!\d)\d")
# A number that is a value, read once per run of digits.
_NUMBER_TOKEN = re.compile(
    "".join(rf"(?<!{part}\s)" for part in NUMBERED_PART) + r"(?<![\d.,])\d+(?:[.,]\d+)*"
)
# A summary, a list, a text to write or translate, or a why-question about what a page says
# ("Tóm tắt báo cáo: doanh thu tăng 12%", "Viết bài giới thiệu sản phẩm giảm giá 30%", "Vì sao
# lạm phát tăng 4%?") reads a percentage instead of computing one.
_SUMMARY_LEAD = re.compile(
    rf"^\s*(?:tóm\s+tắt|liệt\s+kê|vì\s+sao|tại\s+sao|summari[sz]e|list|why)(?!{LETTER})",
    re.IGNORECASE,
)
# A text to write ("Viết bài giới thiệu sản phẩm giảm giá 30%"), unless it is computed from
# data ("Soạn bảng giá mới sau khi tăng 8% từ bảng giá cũ đính kèm").
_WRITE_LEAD = re.compile(rf"^\s*(?:viết|soạn|write|draft)(?!{LETTER})", re.IGNORECASE)
# "Summarize the article about the percentage of remote workers"; "… and give the percentage
# each category takes" asks for it.
_PERCENT_WORD = re.compile(
    rf"(?<!{LETTER})(?:phần\s+trăm|percent(?:ages?)?)(?!{LETTER})", re.IGNORECASE
)
_SECOND_ASK = re.compile(
    rf"(?<!{LETTER})(?:and|then|rồi|và)\s+(?:give|tell|show|calculate|compute|work\s+out|cho"
    rf"|tính|đưa|recalculate|add\s+up)(?!{LETTER})",
    re.IGNORECASE,
)
# Values written as words ("trung bình cộng của năm, bảy và chín", "twenty percent of eighty").
_NUMBER_WORD = re.compile(
    rf"(?<!{LETTER})(?:một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười|mươi|lăm|trăm|nghìn|ngàn|one"
    r"|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty|thirty|forty"
    rf"|fifty|sixty|seventy|eighty|ninety|hundred|thousand)(?!{LETTER})",
    re.IGNORECASE,
)
# Code to write or fix ("Write SQL to get the average salary", "Viết hàm tính tổng trong
# JavaScript"), an opinion ("Is it rude to split the bill?", "… is that a lot?").
_NOT_ASKED = re.compile(
    r"^\s*(?:write|fix|debug|refactor|viết|sửa)\s+(?:\S+\s+){0,3}?(?:functions?|query|queries"
    r"|code|script|program|class|method|regex|hàm|đoạn\s+mã|sql|python|javascript|vba|macro)"
    rf"(?!{LETTER})"
    rf"|^\s*(?:define|định\s+nghĩa)(?!{LETTER})"
    r"|^\s*is\s+it\s+(?:fair|rude|ok|okay|normal|polite|weird|common|appropriate|customary)"
    rf"(?!{LETTER})"
    r"|is\s+(?:that|this)\s+(?:a\s+lot|too\s+much|normal|bad|good|ok|okay|enough|healthy)"
    r"\s*\?\s*$",
    re.IGNORECASE,
)
# A number with a percent sign; the lookbehind starts it once per run of digits.
_PERCENT_TOKEN = re.compile(r"(?<![\d.,])\d+(?:[.,]\d+)?\s*%")
# "Dịch sang tiếng Anh: Giảm giá 10% …": what follows the colon is the text to translate.
_TRANSLATE_LEAD = re.compile(
    rf"^\s*(?:dịch(?!\s+(?:vụ|bệnh|giả|thuật|chuyển|tễ))|translate|viết|soạn|write|draft)"
    rf"(?!{LETTER})[^:\n]*:",
    re.IGNORECASE,
)
# A how-to or a definition without values or data to read ("Làm sao để cộng hai cột trong
# Excel?", "Phần trăm là gì?", "What does SUM do in Excel?", "How to calculate a percentage in
# Excel?") explains a method instead of computing; so does a question whether a text mentions
# a figure ("Bài viết này có đề cập đến doanh thu trung bình ngành không?").
_EXPLAINS = re.compile(
    rf"^\s*(?:làm\s+(?:sao|thế\s+nào)\s+để|hướng\s+dẫn(?:\s+(?:mình|tôi|em|con))?(?:\s+cách)?"
    rf"|giải\s+thích|how\s+(?:do|can|should|does)\s+(?:i|you|we|the|a|an)|how\s+to|explain"
    rf"|vì\s+sao|tại\s+sao|why)(?!{LETTER})"
    # A short "X là gì" names a concept; a long one may ask a result ("Tổng của mười lăm và hai
    # mươi bảy là gì?").
    rf"|^\s*(?:[^\W\d_]+\s+){{1,4}}là\s+gì(?!{LETTER})"
    r"|^\s*what\s+is\s+an?\s+(?:[^\W\d_]+\s+){0,3}[^\W\d_]+\s*\?\s*$"
    rf"|(?<!{LETTER})(?:what\s+does\s+(?:\S+\s+){{1,4}}?(?:do|mean|stand\s+for)|khác\s+(?:nhau|gì)"
    rf"|difference\s+between(?!\s+[$€£]?\d))(?!{LETTER})",
    re.IGNORECASE,
)
_MENTIONS = re.compile(
    rf"(?<!{LETTER})(?:có\s+(?:đề\s+cập|nhắc|nói)|nói\s+gì|nhắc\s+(?:đến|tới)|đề\s+cập)"
    rf"(?!{LETTER})",
    re.IGNORECASE,
)
# A percentage the message only mentions: a why-question, what a text says about it, or a
# yes/no question ("Pin còn 20% thì có nên sạc không?", "Cổ phiếu giảm 7% hôm nay vì sao?").
_PERCENT_MENTION = re.compile(
    rf"(?<!{LETTER})(?:nói\s+gì|nhắc\s+(?:đến|tới)|đề\s+cập|vì\s+sao|tại\s+sao|why|mẹo|tips?"
    rf"|nên\s+làm\s+gì|có\s+nên)(?!{LETTER})",
    re.IGNORECASE,
)
# Data the message points at; an average of it is computed ("chiều cao trung bình của các học
# sinh trong bảng", "nhiệt độ trung bình từ dữ liệu trên", "giá trung bình trên trang này",
# "the total quality score in the sheet").
_DATA_REFERENCE = re.compile(
    rf"(?<!{LETTER})(?:(?:trong|từ|theo|ở|của|trên)\s+(?:các\s+)?(?:bảng|file|tệp|tài\s+liệu"
    r"|dữ\s+liệu|danh\s+sách|sheet|cột|hàng|dòng|số\s+liệu|báo\s+cáo|csv|trang"
    r"|bài\s+(?:viết|báo)|website)|(?:của|trong|trên)\s+các|vừa\s+(?:đọc|gửi|tải)|đọc"
    r"|(?:dữ|số)\s+liệu\s+(?:trên|này|đó)|bảng\s+điểm|trang\s+(?:này|web)|đính\s+kèm"
    # "in the CSV", "from the timesheet", "across these files".
    r"|(?:in|from|across|of|on)\s+(?:the|this|these|those|my|our|attached)\s+(?:csv|tables?"
    r"|files?|sheets?|spreadsheets?|logs?|reports?|results?|invoices?|timesheets?|docs?"
    r"|documents?|modules?|data|pages?|lists?|columns?|rows?|receipts?|statements?|exports?"
    r"|bank\s+statements?|records?|figures|numbers)"
    # "listed above", "the figures above", "the export I pasted", "according to my statement".
    r"|(?:listed|described|shown|given|mentioned|pasted|attached|figures|numbers|data|values"
    r"|expenses|items|table|details|info|information)\s+(?:above|below)|(?:above|below)(?=\s*[?.!]*$)"
    r"|i\s+(?:pasted|uploaded|listed|attached|sent|shared|gave|compared)"
    rf"|according\s+to\s+(?:my|the|this|these|our))(?!{LETTER})",
    re.IGNORECASE,
)
# "cộng hưởng" is computed only as a physical value ("tần số cộng hưởng của mạch LC").
_RESONANCE_VALUE = re.compile(
    rf"(?<!{LETTER})(?:tần\s+số|bước\s+sóng|chu\s+kỳ|điện\s+dung|độ\s+tự\s+cảm|lc|rlc"
    rf"|frequency|hz|khz|mhz)(?!{LETTER})",
    re.IGNORECASE,
)
# Matched on the line with its trailing spaces removed, so one space run is read once.
_QUESTION_END = re.compile(r"(?<!\S)(?:không|chứ|chưa)\s*[?.!]*\Z")
# "Có tính lãi cho khoản vay này được không?" and "… cho mình" ask the assistant to compute.
_ASKS_ASSISTANT = re.compile(
    rf"(?<!{LETTER})(?:được\s+không|cho\s+(?:mình|tôi|em|anh|chị|tớ))(?!{LETTER})",
    re.IGNORECASE,
)


# "split the bill between four of us" gives the count in words.
_SPLIT_COUNT = re.compile(
    rf"(?<!{LETTER})(?:(?:between|among)|the)\s+(?:two|three|four|five|six|seven|eight|nine|ten)"
    rf"(?!{LETTER})",
    re.IGNORECASE,
)
_REQUEST_WORD = re.compile(
    rf"(?<!{LETTER})(?:giúp|hộ|giùm|dùm|please|for\s+me)(?!{LETTER})", re.IGNORECASE
)
_TOTAL_CHECK = re.compile(
    rf"(?<!{LETTER})(?:re-?calculat[^\W\d_]*|re-?comput[^\W\d_]*|fill\s+in|correct(?:ly)?"
    r"|right|wrong|adding\s+up|add\s+up|arithmetic|work\s+out|should\s+go|new\s+numbers"
    rf")(?!{LETTER})",
    re.IGNORECASE,
)


@functools.lru_cache(maxsize=32)
def _total_checked(line):
    """Whether the line asks to check or update a total, read once per line."""
    return bool(_TOTAL_CHECK.search(line))


@functools.lru_cache(maxsize=32)
def _line_cues(line):
    """Per-line cues read once: a quantity question, a yes/no end, data pointed at, a physical
    value, a digit, and a request to the assistant."""
    return (
        bool(_QUANTITY_CUE.search(line)),
        bool(_QUESTION_END.search(line.rstrip())),
        bool(_DATA_REFERENCE.search(line)),
        bool(_RESONANCE_VALUE.search(line)),
        bool(_VALUE.search(line)),
        bool(_ASKS_ASSISTANT.search(line)),
    )


def _asking_subject(before):
    """ "Bạn có tính ..." (a pronoun subject asks), not "Kế hoạch của mình có tính ..."."""
    return (
        len(before) > 1
        and before[-2] in _PRONOUNS
        and (len(before) < 3 or before[-3] != "của")
    )


def _strip_noun(match):
    line = match.string
    quantity, question, data, physical, digit, asks = _line_cues(line)
    if match["resonance"]:
        # "Tần số cộng hưởng của mạch LC là bao nhiêu" computes; "hiện tượng cộng hưởng có mấy
        # loại" and "chụp cộng hưởng từ (MRI) giá bao nhiêu" name.
        return match[0] if quantity and physical else " "
    if match["guarded"] or match["topic"]:
        return match[0] if quantity or digit or data else " "
    if match["named"]:
        # An intention, an inclusion or a named quality, whatever data the line points at
        # ("Kiểm tra tính hợp lệ của dữ liệu"), unless it gives values or asks a quantity.
        if quantity or digit or asks or _REQUEST_AFTER.match(line, match.end()):
            return match[0]
        return " "
    if match["totalrow"]:
        # "Split the total row into lines" edits; "Recalculate the total row", "Update the
        # total line with the new numbers" and "Is the total row adding up?" compute.
        if quantity or digit or data or _total_checked(line):
            return match[0]
        return " "
    before = [
        word.strip(",.;:!?()\"'") for word in _words_before(line, match.start(), 3)
    ]
    previous = before[-1] if before else ""
    if match["level"]:
        # A level or a looked-up measure ("mức lương trung bình của lập trình viên"), unless
        # the line gives values or asks a quantity (or, for a measure, points at data).
        if previous in _CATEGORY_CONTEXT and not (quantity or digit):
            return " "
        if previous in _MEASURE_CONTEXT and not (quantity or digit or data):
            return " "
        return match[0]
    if match["charge"]:
        # "Hóa đơn này có tính VAT không?" asks whether something is charged; "Bạn có tính
        # tiền điện giúp mình không", "… được không" and a line with values ask to compute.
        if (
            previous in ("có", "phải")
            and question
            and not (digit or asks)
            and not _asking_subject(before)
            and not _REQUEST_AFTER.match(line, match.end())
        ):
            return " "
        return match[0]
    kind = "quality" if match["quality"] else "noun" if match["noun"] else None
    if kind:
        if previous not in (_QUALITY_CONTEXT if kind == "quality" else _NOUN_CONTEXT):
            return match[0]
        # "Bạn có tính hiệu quả đầu tư giúp mình không?" asks to compute; "Kế hoạch của mình
        # có tính khả thi không?" (an owner after "của", not a subject) does not.
        if previous == "có" and (
            _asking_subject(before) or _REQUEST_AFTER.match(line, match.end())
        ):
            return match[0]
    return " "


def compute_intent(text):
    """Return True when the message itself asks for a calculation over some values."""
    if not isinstance(text, str) or not text.strip():
        return False
    for line in _normalize(text).splitlines():
        line = _QUOTED.sub(" ", line)
        translate = _TRANSLATE_LEAD.match(line)
        if translate:
            line = line[: translate.end()]
        if _NOT_ASKED.search(line):
            continue
        quantity, question, data, _, digit, asks = _line_cues(line)
        requested = asks or _REQUEST_WORD.search(line)
        if not (
            digit
            or quantity
            or requested
            or _SECOND_ASK.search(line)
            or _SPLIT_COUNT.search(line)
        ):
            if (
                not data
                and _EXPLAINS.search(line)
                and len(_NUMBER_WORD.findall(line)) < 2
            ):
                continue
            asked = question or line.rstrip().endswith("?")
            if asked and _MENTIONS.search(line):
                continue
        mentions = (
            _SUMMARY_LEAD.search(line)
            or _PERCENT_MENTION.search(line)
            or (_WRITE_LEAD.search(line) and not data)
            or (question and not asks and len(_PERCENT_TOKEN.findall(line)) < 2)
        )
        if _SUMMARY_LEAD.search(line) and not _SECOND_ASK.search(line):
            line = _PERCENT_WORD.sub(" ", line)
        line = _MACHINE.sub(_strip_noun, line)
        if (
            mentions
            and not _QUANTITY_CUE.search(line)
            and (
                len(_NUMBER_TOKEN.findall(line)) <= 1
                or not _NUMBER_TOKEN.search(_PERCENT_TOKEN.sub(" ", line))
            )
        ):
            line = _PERCENT_TOKEN.sub(" ", line)
        if _COMPUTE.search(line):
            return True
        if _QUANTITY_CUE.search(line):
            if _CUED_COMPUTE.search(line):
                return True
            if _AS_OF_NOW.search(line) and _line_cues(line)[4]:
                return True
            comparison = _COMPARISON.search(line)
            if comparison and _QUANTITY_CUE.search(line, comparison.end()):
                return True
    return False
