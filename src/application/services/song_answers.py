"""Keep the model's words about a song true to what the host made (ADR-234 §4).

After a song the chat model may write the change as text and say that the song was changed, or
copy the lyrics the host writes itself. These rules read the user's message and the answer; they
never see the audio.
"""

import re

from src.application.services.file_claim_guard import fold

SONG_TOOL = "music.generate"
SONG_NUDGE = (
    "[Host] Chưa có bài nhạc nào được tạo lại: bạn chưa gọi music.generate, nên tệp MP3 vẫn "
    "như cũ. Nếu người dùng muốn đổi bài hát vừa làm (tên, lời, thêm hay bỏ đoạn, giọng, nhạc, "
    "độ dài) hoặc muốn bài khác, hãy gọi music.generate ngay bây giờ với đúng yêu cầu đó. Nếu "
    "họ chỉ hỏi, nhờ dịch hay trò chuyện, hãy trả lời lại bằng chữ và không nói là đã đổi bài "
    "hát."
)
_MADE = (
    "cập nhật|đổi|đặt lại|thêm|viết lại|tạo lại|làm lại|sửa|bỏ|loại bỏ|xóa|xoá|chỉnh|"
    "điều chỉnh|rút|chuyển|tạo thành|tạo xong|tạo mới|hoàn thành"
)
# Claims that the song was changed. Lyrics in the answer alone are none: the reminder spoiled a
# translation and an explanation (measured).
_TOLD = re.compile(
    rf"\bđã (?:được )?(?:{_MADE})\b[^.!?\n]{{0,80}}\b(?:bài|lời|đoạn|nhạc|mp3|câu)\b|"
    rf"\b(?:bài|lời|đoạn|nhạc|câu)\b[^.!?\n]{{0,80}}\bđã được (?:{_MADE})\b|"
    r"\bbài hát mới này\b|"
    r"\b(?:i(?:'ve| have)|has been|have been) (?:\w+ ){0,2}(?:updated|changed|remade|renamed|"
    r"removed|added|shortened)\b",
    re.IGNORECASE,
)
# Read without diacritics: "bo doan 2 di", "Hay quá, giờ đổi sang giọng nam".
_CHANGE = re.compile(
    r"(?:^|[.,;!\n]\s*)(?:(?:ban|hay|vui long|lam on|giup|toi|minh|em|cho|ok|oke|roi|the|thi|gio|"
    r"bay gio|nhung|co the|please|can you|could you|now)\s+)*"
    r"(?:doi|chuyen|rut|cat|keo dai|them|bo|xoa|viet lai|dat lai|lam lai|tao lai|hat lai|sua|"
    r"giam|tang|change|shorten|rename|remove|add|rewrite|make (?:it|the song))\b(?P<rest>.*)"
)
_PART = re.compile(
    r"\b(?:bai|nhac|loi|doan|(?:diep|phien) khuc|cau noi|giong|nhip|toc do|cham|nhanh|giay|"
    r"phut|tua|song|voice|lyrics|verse|chorus|bridge|slower|faster|shorter|longer|seconds)\b"
)
_ELSE = re.compile(
    r"\b(?:file|tep|word|excel|slide|pdf|anh|hinh|tranh|video|clip|email|mail|thu|lich|bang|"
    r"doan van|van ban|bao cao|bai (?:tho|viet|van|bao|tap|thuyet trinh|dang)|code|ma nguon|"
    r"picture|image|letter|table)\b"
)
# "Đặt lại tên bài": which name is for the model to ask or choose.
_NO_NAME = re.compile(
    r"\b(?:ten|tua|title)(?: (?:bai|hat|nhac|cua|khac|di|nhe|nha|giup|toi|minh|cho|nay|moi|the))*"
    r"\W*$"
)
_HEAD = re.compile(
    r"(?:lời bài hát|(?:tiền )?điệp khúc|phiên khúc|đoạn(?: kết)?|cầu nối|kết|mở đầu|"
    r"lyrics|(?:pre[- ]?)?chorus|verse|bridge|intro|outro)\b[^.!?]{0,40}",
    re.IGNORECASE,
)
_BOLD = re.compile(r"\*\*[^*]+\*\*(?: ?\([^()]*\))?:?")
SENTENCE_CHARS = 50
MADE = "Bài hát đã được tạo xong."


def tells_new_song(text):
    """Whether an answer says that the song was changed or made."""
    return _TOLD.search(text) is not None


def asks_song_change(text):
    """Whether a message after a song plainly tells the assistant to change it."""
    words = fold(text)
    found = _CHANGE.search(words)
    return bool(
        found
        and _PART.search(found["rest"])
        and not _ELSE.search(words)
        and not _NO_NAME.search(words)
    )


def without_copied_lyrics(text):
    """The answer without a copy of the lyrics, which the host writes itself; None as it is."""
    lines = text.split("\n")
    plain = [line.strip().strip("*#_: ") for line in lines]
    start = next((i for i, line in enumerate(plain) if _HEAD.fullmatch(line)), None)
    if start is None or sum(bool(line) for line in plain[start + 1 :]) < 2:
        return None
    before = next((i for i in range(start - 1, -1, -1) if plain[i]), None)
    if before is not None and _BOLD.fullmatch(lines[before].strip()):
        start = before
    # Closing words of the model stay: verses are short, a sentence to the user is not.
    end = len(lines)
    while end > start and (
        not plain[end - 1]
        or (len(plain[end - 1]) >= SENTENCE_CHARS and plain[end - 1][-1] in ".!?")
    ):
        end -= 1
    kept = "\n".join(lines[:start]).rstrip(), "\n".join(lines[end:]).strip()
    return "\n\n".join(part for part in kept if part) or MADE
