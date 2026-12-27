"""The shape of a new picture comes from the user's words (ADR-226 §18)."""

import pytest

from src.application.services.picture_shape import picture_shape, shaped_size


@pytest.mark.parametrize(
    "text, shape",
    [
        ("Tạo ảnh dọc một chú mèo cam ngồi bên cửa sổ", "tall"),
        ("vẽ tranh khổ dọc về mùa thu", "tall"),
        ("tao anh doc con meo", "tall"),
        ("a portrait photo of a mountain lake", "tall"),
        ("Tạo ảnh ngang cảnh biển", "wide"),
        ("ảnh bìa Facebook cho quán cà phê", "wide"),
        ("tao anh ngang canh bien", "wide"),
        ("Tạo hình nền điện thoại bầu trời sao", "long_tall"),
        ("poster 9:16 về trà", "long_tall"),
        ("vẽ hình nền máy tính rừng thông", "long_wide"),
        ("ảnh 16:9 thành phố đêm", "long_wide"),
        ("Tạo ảnh người đi dọc bờ biển", None),
        ("Tạo ảnh dọc bờ biển lúc bình minh", None),
        ("vẽ ảnh cô gái đọc sách", None),
        ("ve anh doc sach", None),
        ("tạo ảnh đồng hồ chỉ 9:16:30", None),
        ("vẽ chân dung một ông lão", None),
        ("a landscape with mountains", None),
        ("", None),
        (None, None),
    ],
)
def test_the_words_give_the_shape(text, shape):
    assert picture_shape(text) == shape


@pytest.mark.parametrize(
    "text", ["ảnh dọc", "ảnh ngang", "ảnh 9:16", "ảnh 16:9", "ảnh"]
)
@pytest.mark.parametrize("side", [512, 768, 1024])
def test_a_shaped_size_stays_inside_the_measured_square(text, side):
    width, height = shaped_size((side, side), text)
    assert max(width, height) == side and min(width, height) >= 256
    assert width % 64 == height % 64 == 0


def test_sizes_that_are_no_square_or_unknown_are_kept():
    assert shaped_size(None, "ảnh dọc") is None
    assert shaped_size((640, 512), "ảnh dọc") == (640, 512)
    assert shaped_size((1024, 1024), "ảnh dọc") == (768, 1024)
    assert shaped_size((1024, 1024), "ảnh 16:9") == (1024, 576)
