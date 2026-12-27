"""Keep the model's words about a song true to what the host made (ADR-234 §4).

After a song the chat model may say that the song was changed without making one, or copy the
lyrics the host writes itself. These rules read the answer only; they never see the audio.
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
# The title, "Lời bài hát:" and section names around copied lines.
_HEAD = re.compile(
    r"(?:lời(?: bài hát)?|(?:tiền )?điệp khúc|đoạn|cầu nối|kết|mở đầu|lyrics|"
    r"(?:pre[- ]?)?chorus|verse|bridge|intro|outro)\b[^.!?]{0,40}",
    re.IGNORECASE,
)
_TITLE = re.compile(r"\*\*[^*]+\*\*(?: ?\([^()]*\))?:?")
_HOST_TITLE = re.compile(r"\*\*[^*]+\*\*:? ?\([^()]*\):?")
_HOST_HEAD = re.compile(r"lời bài hát", re.IGNORECASE)
_SENTENCE = re.compile(r".*(?<!\.\.)[.!?]")
SENTENCE_WORDS = 8
MIN_COPIED = 2
MADE = "Bài hát đã được tạo xong."


def tells_new_song(text):
    """Whether an answer says that the song was changed or made."""
    return _TOLD.search(text) is not None


def _bare(line):
    """One line without list, quote, heading and emphasis marks."""
    return line.strip().strip("*#_>-[]() ").rstrip(": ")


def _key(line):
    """One line as it is compared: letters and digits only, no diacritics or case."""
    return " ".join(re.sub(r"[^\w\s]", " ", fold(_bare(line))).split())


def known_lyrics(songs):
    """The comparable lyric lines of song blocks the host wrote (music_tool.host_text)."""
    return {
        _key(line)
        for song in songs
        for line in song.split("\n")
        if _key(line) and not _HEAD.fullmatch(_bare(line)) and not _TITLE.match(line)
    }


def _forged_block(lines):
    """Which lines stand under a title and "Lời bài hát:", the way only the host writes a song.

    The model writes lyrics there that the song does not have (measured), so they go too. The
    block ends at the next sentence, bold line or heading that is no part of a song.
    """
    titled, inside, found = False, False, []
    for line in lines:
        bare = _bare(line)
        if _HOST_HEAD.fullmatch(bare):
            inside = titled
        elif bare:
            titled = _HOST_TITLE.fullmatch(line.strip()) is not None
            marked = line.strip().startswith(("**", "#")) or bare != line.strip(" *_:")
            if _SENTENCE.fullmatch(bare) and len(bare.split()) >= SENTENCE_WORDS:
                inside = False
            elif marked or line.strip().rstrip("*_ ").endswith(":"):
                inside = inside and _HEAD.fullmatch(bare) is not None
        found.append(inside and bool(bare) and not _HEAD.fullmatch(bare))
    return found


def without_copied_lyrics(text, songs):
    """The answer without the lyrics of the new song, which the host writes itself.

    None when it stays as it is. Lines that are in ``songs`` go, with a whole song the model
    wrote in the host's own form and the section names left empty by that. Other words mixed
    into the lyrics, such as chords or a line-by-line translation, keep the whole answer.
    """
    if not songs:
        return None
    known = known_lyrics(songs)
    lines = text.split("\n")
    forged = _forged_block(lines)
    copied = [
        under or (bool(_key(line)) and _key(line) in known)
        for line, under in zip(lines, forged)
    ]
    if sum(copied) < MIN_COPIED:
        return None
    first, last = copied.index(True), len(lines) - copied[::-1].index(True)
    own = [
        line
        for line, gone in zip(lines[first:last], copied[first:last])
        if not gone and _bare(line) and not _HEAD.fullmatch(_bare(line))
    ]
    if own:
        return None
    kept, below = [], False
    # Backwards: a heading goes when nothing but copied lines stood below it.
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index]
        if copied[index]:
            below = True
        elif not _bare(line):
            kept.append(line)
        elif (
            index < last
            and below
            and (
                _HEAD.fullmatch(_bare(line))
                or (index < first and _TITLE.fullmatch(line.strip()))
            )
        ):
            continue
        else:
            below = False
            kept.append(line)
    answer = re.sub(r"\n{3,}", "\n\n", "\n".join(reversed(kept))).strip()
    return answer or MADE
