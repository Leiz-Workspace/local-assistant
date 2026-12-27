"""The shape of a new picture (ADR-226 §18); what the words mean is read by the chat model."""

import pytest

from src.application.services.picture_shape import mentions_shape, shaped_size


@pytest.mark.parametrize(
    "text",
    ["Tạo ảnh dọc con mèo", "tao anh ngang", "poster 9:16", "ảnh bìa Facebook"],
)
def test_a_word_that_can_name_a_shape_is_noticed(text):
    assert mentions_shape(text)


@pytest.mark.parametrize("text", ["Tạo ảnh con mèo", "vẽ minh họa cho story", "", None])
def test_other_requests_cost_no_question(text):
    assert not mentions_shape(text)


@pytest.mark.parametrize("shape", ["tall", "wide", "long_tall", "long_wide"])
@pytest.mark.parametrize("side", [512, 768, 1024])
def test_a_shaped_size_stays_inside_the_measured_square(shape, side):
    width, height = shaped_size((side, side), shape)
    assert max(width, height) == side and 256 <= min(width, height) < side
    assert width % 64 == height % 64 == 0


def test_other_sizes_and_shapes_are_kept():
    assert shaped_size(None, "tall") is None
    assert shaped_size((640, 512), "tall") == (640, 512)
    for shape in ("square", "not_said", None):
        assert shaped_size((1024, 1024), shape) == (1024, 1024)
    assert shaped_size((1024, 1024), "tall") == (768, 1024)
    assert shaped_size((1024, 1024), "long_wide") == (1024, 576)
