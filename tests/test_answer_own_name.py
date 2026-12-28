"""The answer about a new file calls the program Aevra, not "Host" (ADR-233 §2.3)."""

from types import SimpleNamespace

import pytest

from apps.harness.answer_denials import with_own_name
from apps.harness.routes import answer_in_own_name

ASK = "Viết file Word tờ trình xin kinh phí"


@pytest.mark.parametrize(
    ("answer", "shown"),
    (
        ("Host đã tạo thành công 2 tệp.", "Aevra đã tạo thành công 2 tệp."),
        ("Tệp do host tự đặt tên.", "Tệp do Aevra tự đặt tên."),
        ("**Harness** đã sửa tệp.", "**Aevra** đã sửa tệp."),
        ("Xong.\nHost chưa điền số.", "Xong.\nAevra chưa điền số."),
    ),
)
def test_the_program_is_called_by_its_name(answer, shown):
    assert with_own_name(answer, ASK) == shown


@pytest.mark.parametrize(
    "answer",
    (
        "Tôi đã tạo tệp.",
        "Tệp ghi tên máy chủ localhost đã chạy.",
        "Mở http://host đã cấu hình.",
        "Host của chương trình là chị Lan.",
        "`host` là tên cột.",
    ),
)
def test_other_words_stay(answer):
    assert with_own_name(answer, ASK) is None


def test_a_talk_about_a_host_keeps_the_word():
    assert with_own_name("Host đã hết hạn.", "Viết thư báo gia hạn hosting") is None


def test_only_an_answer_about_a_new_file_is_changed():
    messages = [dict(role="user", content=ASK)]
    answer = "Host đã tạo tệp."
    made = SimpleNamespace(answer=answer, artifacts=[{"id": "1"}])
    assert answer_in_own_name(made, messages) == "Aevra đã tạo tệp."
    plain = SimpleNamespace(answer=answer, artifacts=[])
    assert answer_in_own_name(plain, messages) is None
