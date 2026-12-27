"""Vietnamese requests typed without accents, read as the accented request (ADR-203 §29).

"tao file word noi quy chung cu" asks for a file as much as "tạo file word ..." does, but the
creation rules match accented words, so the turn offered no creation tool and the model wrote
manual steps instead. ``with_accents`` puts the accents back on the words those rules read, and
only on them. The rules themselves, with their guards against unrequested files, stay as they
are. The user's own text is never changed: the result is for matching only.

Pure functions: no store, no logging, no I/O.
"""

from __future__ import annotations

import re

from src.application.services.file_claim_guard import fold

# Words that no English sentence holds by chance: one is enough to read the line as Vietnamese.
STRONG = re.compile(
    r"\b(?:tao|soan|xuat|chuan bi|luu|lam|khong|cho (?:toi|minh|em|anh|chi)|"
    r"viet (?:mot|file|tep|don|bao cao|thong bao|van ban|noi dung|cho|giup)|"
    r"lap (?:mot|file|tep|bang|bao cao|danh sach|ke hoach|cho|giup)|"
    r"(?:^|(?:toi|minh|em|anh|chi) )can (?:mot|1|file|tep|cai) (?:\S+ )?(?:word|excel|pdf|slide)|"
    r"(?:chuyen|doi|bien)\b.*\b(?:sang|thanh)|"
    r"^(?:hay )?ve (?:mot|1|con|canh|buc|tranh|chan dung|phong canh))\b"
)
FILE = r"file|tep|word|docx|excel|xlsx|csv|pdf|pptx|powerpoint|markdown|slides?"
THING = rf"{FILE}|tai lieu|van ban|bang tinh|bai thuyet trinh|bai trinh chieu"
VERB = r"tao|soan|viet|xuat|lap|lam|luu|ghi|chuyen|doi|chuan bi"
# "tao cho toi 1 buc ...", the words that may stand between the verb and the picture. After
# "cho" a person comes first: in "tao cho anh file word", "anh" is the reader, not a picture.
MAKE = (
    r"(?:tao|lam|thiet ke)(?: (?:cho|giup|ho) (?:toi|minh|em))?"
    r"(?: (?:mot|1|2|3|vai|may|cai|buc|tam))*"
)
# Words with more than one reading, each decided by its neighbours; first match wins.
READINGS = (
    (r"\bluu y\b", "lưu ý"),
    # Pictures: "buc anh", "tao cho toi anh ...". "cho anh" is the person, "tieng anh" the
    # language, "trung tam anh ngu" a school. "ve" is "vẽ" only where a request opens.
    (r"\bhinh anh\b(?! huong)", "hình ảnh"),
    (r"\b(buc |(?<!trung )tam )anh\b(?! (?:ngu|huong))", r"\1ảnh"),
    (rf"\b({MAKE} )anh\b(?! (?:ngu|huong))", r"\1ảnh"),
    (
        rf"\b({MAKE} )hinh\b(?! (?:thuc|nhu|dang|hoc|tuong|nen tang))",
        r"\1hình",
    ),
    (
        r"^((?:(?:hay|ban|giup (?:toi|minh|em)|(?:toi|minh|em) muon) )*)ve"
        # A chart is drawn by other tools, never as a picture.
        r"(?!(?: (?:cho|giup|toi|minh|em|mot|1|cai))* (?:bieu do|do thi|so do|luu do|bang)\b)"
        r"(?= (?:cho (?:toi|minh|em)|giup|mot|1|con (?!nguoi|so|duong)|canh|buc|tranh|"
        r"chan dung|phong canh)\b)",
        r"\1vẽ",
    ),
    # "noi dung", "xay dung" are not "đừng"; "khong dung word" is "dùng".
    (
        rf"(?<!noi )(?<!su )(?<!ung )(?<!ap )(?<!xay )\bdung(?= (?:co )?(?:{VERB}|can)\b)",
        "đừng",
    ),
    (r"(?<=khong )dung\b|(?<=ko )dung\b", "dùng"),
    (rf"\bkhoi(?= (?:can|phai|{VERB})\b)", "khỏi"),
    (r"\b(?<!luu )tru\b", "trừ"),
    (r"(?<=mot )ban\b|(?<=1 )ban\b|(?<=cac )ban\b|(?<=them )ban\b", "bản"),
    (r"\bban\b", "bạn"),
    (
        r"(?<=\w )nay\b(?<=(?:word|xcel|xlsx|docx|file|.tep|.pdf|lieu|.ban|tinh) nay)",
        "này",
    ),
    (
        r"\bdo\b(?=\s*(?:$|[,.;:!?]|(?:sang|thanh|ra|cho|giup|di|nhe|vao|roi|la)\b))",
        "đó",
    ),
    (r"(?<!file )(?<!tep )(?<!word )(?<!google )\bdoc\b", "đọc"),
    (r"\bviet\b(?! (?:nam|kieu|cong)\b)", "viết"),
    (r"(?<=lam )on\b", "ơn"),
    (r"(?<=cho )chi\b", "chị"),
)
# Words with one reading in a request for a file.
PLAIN = (
    "tạo soạn xuất lập làm lưu đưa vào chuyển đổi biến thành cần muốn tôi mình tệp một "
    "cái các những vài mấy thêm dạng định kiểu giúp hộ mới nhỏ không chẳng chưa phải nên "
    "được hãy có thể ngoại lấy của về từ dịch cách và cùng kèm cả giữa dựa trên gửi hoặc "
    "gì thế như vậy việc hàm lệnh ấy"
).split()
PHRASES = (
    "chuẩn bị|bảng tính|bài thuyết trình|bài trình chiếu|bản trình chiếu|tài liệu|"
    "định dạng|đính kèm|vừa gửi|đã gửi|ở trên|bên trên|giải thích|phân tích|nhận xét|"
    "mô tả|truy vấn|chương trình|công thức|hướng dẫn|làm thế nào|như thế nào|thế nào|"
    "cách nào|bằng cách nào|báo cáo|kết nối|văn bản|thay vì|dịch vụ|dịch bệnh"
).split("|")
WORDS = {fold(word): word for word in (*PHRASES, *PLAIN)}
WORD = re.compile(
    r"\b(?:" + "|".join(sorted(map(re.escape, WORDS), key=len, reverse=True)) + r")\b"
)
_READINGS = tuple((re.compile(pattern), word) for pattern, word in READINGS)
# Music words; the readings run after PLAIN, which already gave "nên", "cả" and "bạn".
MUSIC = re.compile(
    r"\b(?:nhac|bai (?:hat|ca|ru|rap|tinh ca|bolero|ballad)|ca khuc|khuc (?:hat|ca)|sang tac|"
    r"giai dieu|hat cho (?:toi|minh|em|to|anh|chi) nghe|hat (?:mot|1) (?:bai|khuc))\b"
)
_MUSIC_READINGS = tuple(
    (re.compile(rf"\b(?:{pattern})\b"), word)
    for pattern, word in (
        (r"nhac n[eê]n", "nhạc nền"),
        (r"b[aạ]n nhac", "bản nhạc"),
        (r"nhac s[iy]", "nhạc sĩ"),
        (r"nhac cu", "nhạc cụ"),
        (r"nhac vien", "nhạc viện"),
        (r"nhac truong", "nhạc trưởng"),
        (r"nhac kich", "nhạc kịch"),
        (r"nhac ly", "nhạc lý"),
        (r"pho nhac", "phổ nhạc"),
        (r"nhac", "nhạc"),
        (r"c[aả] khuc", "ca khúc"),
        (r"khuc c[aả]", "khúc ca"),
        (r"khuc", "khúc"),
        (r"tinh c[aả]", "tình ca"),
        (r"dan c[aả]", "dân ca"),
        (r"bai c[aả] dao", "bài ca dao"),
        (r"bai c[aả]", "bài ca"),
        (r"bai", "bài"),
        (r"doan", "đoạn"),
        (r"hat", "hát"),
        (r"sang tac", "sáng tác"),
        (r"giai dieu", "giai điệu"),
        (r"loi", "lời"),
        (r"tang", "tặng"),
        (r"nho", "nhờ"),
        (r"gium", "giùm"),
        (r"thu(?= (?:mot|một|1|tạo|viết|làm|sáng))", "thử"),
        (r"vua (?:roi|rồi|nay|này)", "vừa rồi"),
        (r"lai", "lại"),
        (r"noi tieng", "nổi tiếng"),
    )
)
# Known words that are English words too, so they do not show that the line is Vietnamese.
ENGLISH = frozenset(
    "can the lap ham gi ca va nen dang lay kem bien doi me nay do on may phai".split()
)
# Fewer other known words than this, without a strong word, may be an English sentence.
ENOUGH_WORDS = 2
# A short unaccented yes. "da" (đã), "chan" (chán) and "o" are left out: they are not a yes.
YES = frozenset("co u um uh duoc vang ok oke okie okay dc".split())
YES_REST = YES | frozenset(
    "lam tao xuat ve di nhe nha luon giup minh toi em voi ban roi ngay a cho do vay the "
    "lai dong y".split()
)
YES_WORDS = 8


def is_unaccented(text):
    """True when ``text`` has letters and none of them carries a Vietnamese mark."""
    return text.isascii() and any(char.isalpha() for char in text)


def with_accents(line):
    """``line`` with the accents of its request words, or ``line`` itself.

    ``line`` is lower case. A line that holds any accent, or that does not read as
    Vietnamese, is returned unchanged.
    """
    if not is_unaccented(line):
        return line
    known = {match[0] for match in WORD.finditer(line)} - ENGLISH
    if not STRONG.search(line) and len(known) < ENOUGH_WORDS:
        return line
    return _accented(line)


def _accented(line):
    for pattern, word in _READINGS:
        line = pattern.sub(word, line)
    return WORD.sub(lambda match: WORDS[match[0]], line)


def with_music_accents(line):
    """``with_accents`` for a request about a song (ADR-234): its music words are read too.

    Kept apart so that every other reader of a line without accents stays as it is.
    """
    if not is_unaccented(line) or not MUSIC.search(line):
        return with_accents(line)
    line = _accented(line)
    for pattern, word in _MUSIC_READINGS:
        line = pattern.sub(word, line)
    return line


def says_yes(text):
    """True when an unaccented message only agrees: "co, lam di", "dong y"."""
    if not is_unaccented(text):
        return False
    words = re.findall(r"[a-z]+", text.lower())
    return (
        0 < len(words) <= YES_WORDS
        and all(word in YES_REST for word in words)
        and (any(word in YES for word in words) or "dong y" in " ".join(words))
    )
