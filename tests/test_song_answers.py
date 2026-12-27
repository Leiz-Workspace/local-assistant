"""The rules that keep an answer true to the song the host made (ADR-234 §4)."""

import pytest

from src.application.services.song_answers import (
    MADE,
    tells_new_song,
    without_copied_lyrics,
)


def test_a_claim_is_recognised_and_plain_facts_are_not():
    assert tells_new_song("Dạ, bài hát phiên bản 30 giây đã được tạo xong.")
    assert tells_new_song("Tôi đã loại bỏ đoạn 2 khỏi bài hát.")
    assert not tells_new_song("Bài hát đã tạo dài 1 phút.")
    assert not tells_new_song("Bản dịch: Autumn in Hanoi")


SONG = (
    "**Thu** (1 phút)\n\nLời bài hát:\n\n**Đoạn 1**\n\nChữ của bài\nMột dòng khác\n\n"
    "**Điệp khúc**\n\nDòng điệp khúc"
)
COPY = "Chữ của bài\nMột dòng khác"
CLOSING = "Nếu bạn muốn điều chỉnh thêm giọng hát hoặc nhạc cụ, cứ bảo tôi nhé!"


@pytest.mark.parametrize(
    "answer, kept",
    [
        (f"Xong.\n\n**Thu** (1 phút)\n\nLời bài hát:\n\n{COPY}", "Xong."),
        (
            f"Xong.\n\n**Đoạn 1 (đã sửa):**\n{COPY}\n\n{CLOSING}",
            f"Xong.\n\n{CLOSING}",
        ),
        (f"Xong.\n\n[Verse 1]\n{COPY}\n\nChorus:\n> Dòng điệp khúc", "Xong."),
        (f"**Đoạn 1**\n\n{COPY}", MADE),
        ("Đã tạo bài hát.", None),
        ("Lời bài hát:\n\nở ngay dưới", None),
        # Lyrics the model made up under the host's heading, up to its next sentence.
        (
            "Xong.\n\n**Phố Cổ** (30 giây)\n\n*Lời bài hát:*\n\n**Đoạn 1**\nDòng bịa một\n"
            f"Dòng bịa hai...\n\n{CLOSING}",
            f"Xong.\n\n{CLOSING}",
        ),
        ("Lời bài hát tiếng Anh:\nWords of it\nAnother line", None),
        # Words of the model's own stay: a translation, chords, one quoted line.
        ("Bản dịch tiếng Anh:\n\n**Đoạn 1**\nWords of it\nAnother line", None),
        ("**Đoạn 1**: Am - F - C - G\n**Điệp khúc**: F - G - Am", None),
        ("Câu “Chữ của bài” ý nói về mùa thu.", None),
        ("Am F\nChữ của bài\nC G\nMột dòng khác", None),
        ("Bản dịch bạn cần:\n\n**Lời bài hát:**\nWords of it\nAnother line", None),
        (
            f"**Thu** (1 phút)\n\nLời bài hát:\n{COPY}\n\n**Thư gửi mẹ**\n\nMẹ kính yêu,\n"
            "Con viết thư này",
            "**Thư gửi mẹ**\n\nMẹ kính yêu,\nCon viết thư này",
        ),
    ],
)
def test_only_lines_of_the_song_are_cut(answer, kept):
    assert without_copied_lyrics(answer, [SONG]) == kept


def test_without_a_song_nothing_is_cut():
    assert without_copied_lyrics(f"Xong.\n{COPY}", []) is None
