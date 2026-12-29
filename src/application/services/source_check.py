"""Find person names in a created file that no source of the turn gives (owner 2026-12-05).

Live 2026-12-05: a "sách hay" file paired books found by web.search with authors the model
remembered ("Bí mật hậu cung" with Nguyễn Huy Tưởng), although the search results named
no such author. The owner asked that what the model writes be compared with the retrieved
facts. This check is lexical and narrow on purpose: it looks only at Vietnamese person
names (a common surname followed by two or three capitalized syllables) and only says
whether the same name occurs in the turn's source text or in the user's own words.
"""

import re
import unicodedata
from collections.abc import Mapping
from urllib.parse import unquote

from src.application.services.fetch_provenance import message_text

# Common Vietnamese surnames. A name must start with one of them, so a capitalized title
# such as "Lịch Sử Việt Nam" or a table header is never taken for a person.
SURNAMES = frozenset(
    "nguyễn trần lê phạm hoàng huỳnh phan vũ võ đặng bùi đỗ hồ ngô dương lý đào đoàn "
    "vương trịnh trương đinh lâm phùng mai tô tạ cao lương kiều thái hứa quách chu châu "
    "lưu mạc tôn thân khúc triệu doãn diệp giang hà la lại lục mã nghiêm phí quan tăng "
    "thạch viên ninh kim từ hàn cù bạch bế đàm hầu khổng nông phó tiêu ung".split()
)
# Surnames that seldom head an ordinary capitalized phrase; NOT_NAMES lists the common
# words they do head. Every other surname is also a common word or a place prefix ("Mã
# Sản Phẩm", "Lý Do Chọn", "Hồ Hoàn Kiếm", "Phan Xi Păng", "Hoàng Liên Sơn", review
# 2026-12-05), so it starts a name only before a common middle name.
CORE_SURNAMES = frozenset(
    "nguyễn trần lê huỳnh đặng bùi ngô trịnh trương phùng quách đỗ đinh dương".split()
)
MIDDLE_NAMES = frozenset(
    "văn thị hữu đức công quang minh ngọc xuân thanh kim gia duy đình tiến mạnh quốc "
    "trọng thế bá như thu hồng huy khắc phương hoài bảo đăng sĩ viết tuấn cao".split()
)
NOT_NAMES = frozenset(
    "hoàng gia|hoàng thành|hoàng hôn|hoàng đế|hoàng tử|hoàng hậu|hoàng cung|hoàng triều|"
    "hoàng kim|hoàng thượng|hoàng thái|phạm vi|phạm nhân|phạm pháp|phạm lỗi|phạm tội|"
    "vũ trụ|vũ khí|vũ điệu|vũ công|vũ trường|vũ bão|vũ đài|võ thuật|võ sĩ|võ đường|"
    "võ công|đỗ xe|dương lịch|dương tính|dương cầm|đinh ốc|phan rang|phan thiết|"
    "trần nhà|lê dương|vương quốc|kim ngọc|cao nguyên|dương đông|ngô đồng|đinh lăng|phí bảo|"
    "tăng thu|từ thanh|hàn quốc".split("|")
)
# Runs of words separated by single spaces; punctuation and digits end a run.
PHRASE = re.compile(r"[^\W\d_]+(?:[ \u00a0][^\W\d_]+)*")
WORD = re.compile(r"[^\W\d_]+")
MIN_WORDS, MAX_WORDS = 3, 4


def titled(word):
    """True for a capitalized syllable such as "Tưởng" (one capital, then lower case)."""
    return word[:1].isupper() and (len(word) == 1 or word[1:].islower())


def starts_name(words):
    """True when the capitalized words start with a surname that begins a person name."""
    first, second = words[0].casefold(), words[1].casefold()
    if f"{first} {second}" in NOT_NAMES:
        return False
    return first in CORE_SURNAMES or (first in SURNAMES and second in MIDDLE_NAMES)


def name_spans(text):
    """Return ``(start, end, name)`` of the person-name candidates of an NFC text.

    A candidate ends a run of capitalized words: a surname and then capitalized syllables,
    three or four words in all, with a surname rule from ``starts_name``. A longer run
    ("Lý Do Chọn Đề Tài") is a title, not a name, unless its last three or four words form
    one ("Ông Nguyễn Văn Ba"). A last word of one letter ("Nguyễn Văn A") is a placeholder.
    """
    spans = []
    for phrase in PHRASE.finditer(text):
        words = [
            (phrase.start() + found.start(), phrase.start() + found.end(), found[0])
            for found in WORD.finditer(phrase[0])
        ]
        index = 0
        while index < len(words):
            end = index
            while end < len(words) and titled(words[end][2]):
                end += 1
            if end == index:
                index += 1
                continue
            for first in range(max(index, end - MAX_WORDS), end - MIN_WORDS + 1):
                run = [word for _, _, word in words[first:end]]
                if starts_name(run) and len(run[-1]) > 1:
                    start, stop = words[first][0], words[end - 1][1]
                    spans.append((start, stop, text[start:stop]))
                    break
            index = end
    return spans


def person_names(text):
    """Return the person-name candidates of a text, in order, without repeats."""
    names = []
    for _, _, name in name_spans(unicodedata.normalize("NFC", text)):
        if name not in names:
            names.append(name)
    return names


def folded(text):
    """Lower-case text without diacritics, words joined by single spaces.

    URL slugs ("nguyen-huy-tuong") and unaccented copies of a name then match the name.
    The legacy "Ð" (U+00D0, "ð" once case-folded) of older pages folds like "đ".
    """
    text = unicodedata.normalize("NFD", text.casefold())
    text = text.replace("đ", "d").replace("ð", "d")
    text = "".join(c for c in text if not unicodedata.category(c).startswith("M"))
    return " ".join(re.sub(r"[\W_]+", " ", text).split())


# The name of a street or a school is not a person. Only words that no office or compound ends
# with are here ("chủ tịch xã", "thủ quỹ"): a needless line costs less than a missed name.
PLACE_BEFORE = re.compile(
    r"(?<!\w)(?:đường|(?<!đường )(?<!khu )phố|đại lộ|ngõ|hẻm|thpt|thcs|tiểu học|mầm non|"
    r"(?<!nhà )(?<!thị )(?<!môi )(?<!hiện )(?<!công )trường|bệnh viện|công viên)\s+$",
    re.IGNORECASE,
)
# "Số 12 Trần Hưng Đạo" and "12 Trần Hưng Đạo, quận 1"; "Nhóm 1 Lê Minh Tuấn" is a person.
NUMBER_BEFORE = re.compile(
    r"(?<![\w/.,])\d{1,4}[a-z]?(?:/\d+[a-z]?)*\s+$", re.IGNORECASE
)
HOUSE_BEFORE = re.compile(r"(?<!\w)(?:số(?: nhà)?|địa chỉ|tại)\s*:?\s*$", re.IGNORECASE)
DISTRICT_AFTER = re.compile(
    r"\s*,\s*(?:quận|q\.|phường|p\.|huyện|xã|thị xã|thành phố|tp)", re.IGNORECASE
)


def names_place(text, start, end):
    """True when the name at ``start``..``end`` is that of a street or a school."""
    before = text[:start]
    if PLACE_BEFORE.search(before):
        return True
    number = NUMBER_BEFORE.search(before)
    return bool(number) and bool(
        HOUSE_BEFORE.search(before[: number.start()]) or DISTRICT_AFTER.match(text, end)
    )


def unsourced_names(texts, allowed):
    """Return the person names in ``texts`` that the ``allowed`` text does not contain.

    A percent-encoded URL ("Nguy%E1%BB%85n_Huy_T%C6%B0%E1%BB%9Fng") counts in its decoded
    form too.
    """
    haystack = f" {folded(allowed)} {folded(unquote(allowed))} "
    names = source_names(allowed)
    found = []
    for text in texts:
        text = unicodedata.normalize("NFC", text)
        for start, end, name in name_spans(text):
            if (
                name not in found
                and not names_place(text, start, end)
                and not sourced(name, haystack, names)
            ):
                found.append(name)
    return found


def source_names(allowed):
    """The folded names of the allowed text: a surname to the end of a capitalized run.

    Two words are enough here ("Nguyễn Du wrote"), so a candidate that only added a word to
    a whole source name ("Nguyễn Du Tác Phẩm") still finds it.
    """
    names = set()
    for phrase in PHRASE.finditer(unicodedata.normalize("NFC", allowed)):
        words = phrase[0].split()
        index = 0
        while index < len(words):
            end = index
            while end < len(words) and titled(words[end]):
                end += 1
            for first in range(index, end - 1):
                if words[first].casefold() in SURNAMES:
                    names.add(folded(" ".join(words[first:end])))
            index = max(end, index + 1)
    return names


def sourced(name, haystack, names):
    """True when the haystack holds the name, or a whole source name is a prefix of it.

    A sourced name followed by a capitalized word ("Nguyễn Nhật Ánh Biography") is one
    candidate to ``name_spans`` (review 2026-12-05). Only a whole name of the source vouches
    for it: "Nguyễn Nhật Minh" in a source never covers "Nguyễn Nhật Ánh", and "Nguyễn Thị
    Minh Thái" never covers "Nguyễn Thị Minh Khai".
    """
    if f" {folded(name)} " in haystack:
        return True
    words = name.split()
    return any(
        folded(" ".join(words[:size])) in names for size in range(len(words) - 1, 1, -1)
    )


def owner_words(messages, *extra):
    """The owner's own text: user and system turns, plus ``extra`` texts such as memory.

    A system turn of the request is the conversation's system message, which the owner
    writes in the web UI. Fetch provenance keeps trusting user turns only; this text only
    decides which names the source check counts as given by the owner.
    """
    texts = []
    if isinstance(messages, (list, tuple)):
        for item in messages:
            if isinstance(item, Mapping) and item.get("role") in ("user", "system"):
                texts.append(message_text(item))
    texts.extend(text for text in extra if isinstance(text, str))
    return "\n".join(text for text in texts if text).strip()


# A reply that holds one of these warned about unsourced names; it vouches for no name.
WARNING = re.compile(
    r"cần kiểm tra|chưa (?:được |có )?(?:nguồn[^.\n]{0,40})?(?:xác nhận|xác minh|kiểm chứng)"
    r"|(?:không có|chưa thấy) trong (?:các |bất kỳ )?nguồn|chưa có nguồn"
)


def warns(reply):
    """True when a reply says that something in it has to be checked or has no source."""
    return bool(WARNING.search(reply.casefold()))


def reply_names_text(messages):
    """The earlier assistant replies that carry no unsourced-name warning.

    The host asks the reply to say which names no source confirmed, and a reply may put
    that warning anywhere: after a list, in another paragraph or in its own words (review
    2026-12-05). Such a reply vouches for none of its names.
    """
    texts = []
    if isinstance(messages, (list, tuple)):
        for item in messages:
            if isinstance(item, Mapping) and item.get("role") == "assistant":
                text = message_text(item)
                if not warns(text):
                    texts.append(text)
    return "\n".join(texts)
