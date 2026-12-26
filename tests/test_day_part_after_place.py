"""The part of a day behind a place is not the place's name (ADR-203 §44)."""

import pytest

from src.application.services import plan_review

ASK = "viet file word thong bao don ve sinh khu pho sang chu nhat"


@pytest.mark.parametrize(
    "typed,read",
    [
        (ASK, "dọn vệ sinh khu phố vào sáng chủ nhật"),
        ("thong bao hop to dan pho toi thu bay", "họp tổ dân phố vào tối thu bay"),
        ("cat nuoc chung cu sang ngay 5/1", "chung cư vào sáng ngay 5/1"),
        ("Don ve sinh Khu pho sang mai", "vào sáng mai"),
        # No day follows.
        ("khu pho sang dep van minh", "khu phố sang dep"),
    ],
)
def test_the_users_line_is_read_with_the_part_of_the_day(typed, read):
    assert read in plan_review.read_words(typed)


def test_a_line_with_accents_is_left_as_it_is():
    line = "dọn vệ sinh khu phố sáng chủ nhật"
    assert plan_review.read_words(line) == line


@pytest.mark.parametrize(
    "text,right",
    [
        # Development runs, 2026-12-27.
        ("Thông báo dọn vệ sinh khu phố Sáng", "Thông báo dọn vệ sinh khu phố"),
        ("TỔ CHỨC DỌN VỆ SINH KHU PHỐ SÁNG", "TỔ CHỨC DỌN VỆ SINH KHU PHỐ"),
        ("Ban quản lý khu phố Sáng\nNgày", "Ban quản lý khu phố\nNgày"),
        ("tại khu phố Sáng, vào Chủ nhật", "tại khu phố, vào Chủ nhật"),
        # The morning of a day, and a place that is bright.
        ("Dọn vệ sinh khu phố Sáng Chủ nhật", None),
        ("DỌN VỆ SINH KHU PHỐ SÁNG CHỦ NHẬT", None),
        ("dọn vệ sinh khu phố sáng chủ nhật", None),
        ("vì một khu phố sáng, xanh, sạch", None),
        ("KHU PHỐ SÁNG - XANH - SẠCH", None),
        ("Khu phố Sáng Tạo", None),
        ("Khu phố Sáng Đông họp", None),
    ],
)
def test_the_part_of_the_day_is_no_name_in_a_file(text, right):
    assert plan_review.right_accents(text, ASK) == (right or text)


@pytest.mark.parametrize(
    "ask",
    [
        "viết thông báo dọn vệ sinh khu phố Sáng chủ nhật",
        "viet thong bao don ve sinh khu pho Sang chu nhat",
        "viet thong bao don ve sinh khu pho sang dep",
    ],
)
def test_a_name_the_user_gave_stays(ask):
    text = "Ban quản lý khu phố Sáng"
    assert plan_review.right_accents(text, ask) == text


def test_a_wording_with_the_wrong_name_is_not_followed():
    wrong = "Thông báo dọn vệ sinh khu phố Sáng, chủ nhật"
    assert plan_review.misread_request(ASK, wrong)
    assert not plan_review.misread_request(
        ASK, "Thông báo dọn vệ sinh khu phố sáng chủ nhật"
    )
