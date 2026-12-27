"""The rules that keep an answer true to the song the host made (ADR-234 §4)."""

import pytest

from src.application.services.song_answers import (
    MADE,
    asks_song_change,
    tells_new_song,
    without_copied_lyrics,
)


@pytest.mark.parametrize(
    "text",
    [
        "Đổi sang giọng nam trầm, chậm hơn một chút",
        "Rút ngắn bài hát còn 30 giây",
        "bo doan 2 di",
        "Thêm một đoạn điệp khúc ở cuối",
        "Viết lại lời 2 cho buồn hơn",
        "Hay quá, giờ đặt lại tên bài là Phố Cổ",
        "Bạn đổi giọng nữ giúp mình được không?",
        "Make it slower",
        "Can you remove the bridge?",
    ],
)
def test_a_plain_change_is_recognised(text):
    assert asks_song_change(text)


@pytest.mark.parametrize(
    "text",
    [
        "Dịch lời bài này sang tiếng Anh",
        "Lời bài hát có ý nghĩa gì vậy",
        "Bài này dài bao lâu?",
        "Hay quá, cảm ơn bạn",
        "Thêm một đoạn giới thiệu vào thư mời",
        "Sửa bài văn này giúp mình",
        "Đổi lời mở đầu trong file Word",
        "Đặt lại tên bài",
        "Đổi tên khác cho bài này đi nhé!",
        "Đổi 100 USD ra tiền Việt",
        "Xóa bảng ở phút cuối cuộc họp",
        "Vì sao trời mưa làm nhịp sống chậm lại?",
        "",
    ],
)
def test_other_requests_are_left_alone(text):
    assert not asks_song_change(text)


def test_a_claim_is_recognised_and_plain_facts_are_not():
    assert tells_new_song("Dạ, bài hát phiên bản 30 giây đã được tạo xong.")
    assert tells_new_song("Tôi đã loại bỏ đoạn 2 khỏi bài hát.")
    assert not tells_new_song("Bài hát đã tạo dài 1 phút.")
    assert not tells_new_song("Bản dịch: Autumn in Hanoi")


CLOSING = "Nếu bạn muốn điều chỉnh thêm giọng hát hoặc nhạc cụ, cứ bảo tôi nhé!"


@pytest.mark.parametrize(
    "answer, kept",
    [
        ("Xong.\n\n**Thu** (1 phút)\n\nLời bài hát:\n\nLá rơi\nGió bay", "Xong."),
        (
            f"Xong.\n\n**Đoạn 2 (đã sửa):**\nLá rơi\nGió bay\n\n{CLOSING}",
            f"Xong.\n\n{CLOSING}",
        ),
        ("**Verse 1**\n\nLeaves fall\nWind blows", MADE),
        ("Đã tạo bài hát.", None),
        ("Đoạn 2 đã được viết lại.\n\nBạn nghe thử nhé.\nCảm ơn bạn.", None),
        ("Lời bài hát:\n\nở ngay dưới", None),
    ],
)
def test_only_a_copy_of_the_lyrics_is_cut(answer, kept):
    assert without_copied_lyrics(answer) == kept
