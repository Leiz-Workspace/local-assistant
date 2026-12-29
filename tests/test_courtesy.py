"""Which latest messages are only a greeting, thanks or a goodbye."""

import pytest

from src.application.services.courtesy import only_courtesy


@pytest.mark.parametrize(
    "text", ["Xin chào bạn", "cảm ơn bạn nhé", "hello", "Tạm biệt!"], ids=ascii
)
def test_courtesy_lines(text):
    assert only_courtesy(text) is True


@pytest.mark.parametrize(
    "text",
    ["ok", "có", "Hợp đồng này hết hạn khi nào?", "chào, tóm tắt tệp", "?!", "", None],
    ids=ascii,
)
def test_replies_questions_and_empty_text_are_not_courtesy(text):
    assert only_courtesy(text) is False
