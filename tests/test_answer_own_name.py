"""The answer about a new file calls the program Aevra, not "Host" (ADR-233 §2.3)."""

from types import SimpleNamespace

import pytest

from apps.harness.answer_denials import FileIdStream, with_own_name, without_file_ids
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


ID = "e0a1d05f-d188-4a5a-8fd7-34464125c8d2"


@pytest.mark.parametrize(
    "answer, shown",
    [
        (f"Trong tệp `a.txt` (file_id: `{ID}`), có", "Trong tệp `a.txt`, có"),
        (f"Tệp **a.txt** (file_id={ID}) có", "Tệp **a.txt** có"),
        (
            f'Theo báo cáo (file "a.pdf", file_id={ID}), hợp',
            'Theo báo cáo (file "a.pdf"), hợp',
        ),
        (f"Tệp a.txt; file_id: `{ID}`, có", "Tệp a.txt, có"),
        (f"*Nguồn: `a.docx` (theo file_id: `{ID}`)*", "*Nguồn: `a.docx`*"),
        (f"Nguồn: [a.txt](file://{ID}).", "Nguồn: a.txt."),
    ],
)
def test_the_id_of_a_file_is_not_shown(answer, shown):
    assert without_file_ids(answer, "Tuyển mấy người?") == shown
    for size in (1, 3, 7, 50):
        stream = FileIdStream("Tuyển mấy người?")
        parts = [answer[at : at + size] for at in range(0, len(answer), size)]
        told = [stream.feed(part) for part in parts] + [stream.feed("", True)]
        assert "".join(told) == shown


@pytest.mark.parametrize(
    "code",
    [
        f'data = client.download(file_id="{ID}")',
        f'client.share("an@x.vn", file_id="{ID}")',
        f"client.open(file_id={ID})",
    ],
)
def test_the_argument_of_a_call_in_code_stays(code):
    """The user asked for an example: "client.download" alone does not run."""
    answer = f"```python\n{code}\n```"
    assert without_file_ids(answer, "Viết ví dụ tải tệp") is None
    for size in (1, 3, 4, 7, 50):
        stream = FileIdStream("Viết ví dụ tải tệp")
        parts = [answer[at : at + size] for at in range(0, len(answer), size)]
        told = [stream.feed(part) for part in parts] + [stream.feed("", True)]
        assert "".join(told) == answer


def test_an_id_that_is_asked_for_or_is_content_stays():
    answer = f"Tệp a.txt (file_id: {ID})"
    assert without_file_ids(answer, "file_id của a.txt là gì?") is None
    assert without_file_ids(f"Mã đơn hàng ({ID}) đã gửi.", "Đơn nào?") is None
    # Nothing is lost or put off for long by a bracket that holds something else.
    stream = FileIdStream("Đơn nào?")
    assert stream.feed("Có 2 lỗi (dòng 4") == "Có 2 lỗi"
    assert stream.feed(" và 9). Hết [1") == " (dòng 4 và 9). Hết "
    assert stream.feed("] ", last=True) == "[1] "
