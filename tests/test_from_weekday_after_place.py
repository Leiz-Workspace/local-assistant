"""The day a work starts, behind a place, is not the place's name (ADR-203 §46)."""

import pytest

from src.application.services import plan_review

ASK = "viet file word thong bao sua duong khu pho tu thu hai"


@pytest.mark.parametrize(
    "typed,read",
    [
        (ASK, "khu phố từ thứ hai"),
        ("cat nuoc chung cu tu thu tu den thu sau", "chung cư từ thứ tư den thu sau"),
        ("sua duong Nguyen Trai tu Thu Bay", "Nguyen Trai từ thứ bảy"),
        ("cat dien khu pho tu ngay 5/1", "khu phố từ ngay 5/1"),
        ("cat nuoc khu pho 3 tu 8 gio den 11 gio", "khu phố 3 từ 8 gio"),
        ("don ve sinh khu pho tu sang chu nhat", "khu phố từ sáng chủ nhật"),
        # Other words with the same letters, and a name the user gave.
        ("bao cao du an dau tu thu hai", "dau tu thu hai"),
        ("mo ta phan tu thu hai", "phan tu thu hai"),
        ("thong bao khu pho Tu Thu Hai", "khu phố Tu Thu Hai"),
        ("noi quy to tu quan", "tổ tự quản"),
    ],
)
def test_the_users_line_is_read_with_the_day_it_starts(typed, read):
    assert read in plan_review.read_words(typed)


def test_a_line_with_accents_is_left_as_it_is():
    line = "sửa đường khu phố từ thứ hai"
    assert plan_review.read_words(line) == line


@pytest.mark.parametrize(
    "text,right",
    [
        # A development run, 2026-12-27.
        ("Ban quản lý khu phố Tự Thu Hai", "Ban quản lý khu phố"),
        ("Ban quản lý khu phố Từ Thứ Hai\nNgày", "Ban quản lý khu phố\nNgày"),
        ("Sửa đường khu phố tự thu hai", "Sửa đường khu phố từ thứ hai"),
        ("SỬA ĐƯỜNG KHU PHỐ TỰ THU HAI", "SỬA ĐƯỜNG KHU PHỐ TỪ THỨ HAI"),
        ("Tự thu hai, xe đi đường khác", "Từ thứ hai, xe đi đường khác"),
        # Another run: the second block.
        ("Báo cáo sửa đường khu phố thứ hai", "Báo cáo sửa đường khu phố từ thứ hai"),
        ("SỬA ĐƯỜNG KHU PHỐ THỨ HAI", "SỬA ĐƯỜNG KHU PHỐ TỪ THỨ HAI"),
        ("sửa đường khu phố thứ Hai tuần tới", None),
        ("sửa đường khu phố thứ ba", None),
        # Right as they are.
        ("Sửa đường khu phố từ thứ Hai", None),
        ("Sửa Đường Khu Phố Từ Thứ Hai", None),
        ("SỬA ĐƯỜNG KHU PHỐ TỪ THỨ HAI", None),
        ("Từ Thứ Hai, xe đi đường khác", None),
        ("dự án đầu tư thứ hai", None),
        # Not the day the user typed.
        ("khu phố Tự Thu Ba", None),
        ("khu phố Tự Do", None),
    ],
)
def test_the_day_is_no_name_in_a_file(text, right):
    assert plan_review.right_accents(text, ASK) == (right or text)


@pytest.mark.parametrize(
    "ask",
    [
        "viết thông báo sửa đường khu phố Tự Thu Hai",
        "viet thong bao sua duong khu pho Tu Thu Hai",
        "viet bao cao du an dau tu thu hai cua khu pho",
    ],
)
def test_a_name_the_user_gave_stays(ask):
    text = "Ban quản lý khu phố Tự Thu Hai"
    assert plan_review.right_accents(text, ask) == text


@pytest.mark.parametrize(
    "ask,wording,wrong",
    [
        (ASK, "Thông báo sửa đường khu phố thứ hai", True),
        (ASK, "Báo cáo sửa đường khu phố từ thứ Hai", True),
        (ASK, "Thông báo sửa đường khu phố thứ Hai tuần tới", False),
        ("viet file word thong bao sua duong tu thu hai", "Báo cáo sửa đường", True),
        # Two kinds of paper: either may be the subject.
        (
            "viet file word thong bao ke hoach sua duong",
            "Thông báo kế hoạch sửa đường",
            False,
        ),
    ],
)
def test_another_paper_or_block_is_not_followed(ask, wording, wrong):
    assert plan_review.misread_request(ask, wording) == wrong


def test_a_wording_with_the_wrong_name_is_not_followed():
    assert plan_review.misread_request(ASK, "Thông báo sửa đường khu phố Tự Thu Hai")
    assert not plan_review.misread_request(
        ASK, "Thông báo sửa đường khu phố từ thứ Hai"
    )
