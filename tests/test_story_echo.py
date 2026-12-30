"""ADR-249: a story that tells the same thing over is seen, and told to CORE."""

import pytest

from src.application.services import story_echo
from src.application.services import writing_templates as writing

FIRST = "Tôi nhìn cái chảo gang đen nhẵn treo trên tường, lòng nặng trĩu."
AGAIN = "Chị lấy cái chảo gang đen nhẵn xuống. Trời bên ngoài đã tối hẳn."
OTHER = "Mưa rơi lộp độp trên mái tôn, chẳng ai nói với ai câu nào."


def test_a_scene_that_tells_the_same_is_measured():
    assert story_echo.echo([OTHER], [FIRST]) == 0
    assert 0.3 < story_echo.echo([AGAIN], [FIRST]) < 0.5
    # Inside one scene too, and an empty scene is no fault.
    assert story_echo.echo([FIRST, AGAIN], []) > 0.1
    assert story_echo.echo([], [FIRST]) == 0


def test_what_people_say_may_come_again():
    said = "– Con đã nói với mẹ là con không đi đâu cả."
    assert story_echo.echo([said], [said]) == 0


def test_a_thing_is_described_once():
    thing = dict(ten="cái chảo", ta="bằng gang, đen nhẵn")
    assert "không tả lại" not in writing.thing_line(thing, "")
    assert "không tả lại" not in writing.thing_line(thing, "Trời mưa.")
    assert "không tả lại" in writing.thing_line(thing, "Chị treo cái chảo lên.")


SIT = "Phong ngồi trên chiếc ghế thủng, nhìn con chó Vàng gặm xương cá"
PLOT = [
    dict(o_dau="Nhà kho, sáng", viec="Phong đẩy xe gỗ ra sân", thay_doi="Bà bước ra"),
    dict(o_dau="Nhà kho, trưa", viec=SIT, thay_doi="Bà đặt đồng hồ lên bàn thờ"),
    dict(o_dau="Bến xe, chiều", viec="Lan chạy theo giữ cậu lại", thay_doi="Xe đi mất"),
    dict(o_dau="Bến xe, tối", viec=f"{SIT}, nói sẽ đi", thay_doi="Lan khóc"),
]


def test_an_outline_that_goes_round_in_circles_is_seen():
    same = writing.same_events(PLOT)
    assert same == [(4, 2)]
    assert "cảnh 4 lặp cảnh 2" in writing.other_events(PLOT, same)
    assert writing.same_events(PLOT[:3]) == []
    assert writing.same_events([]) == []


def test_a_scene_goes_on_from_what_has_happened():
    assert writing.so_far(PLOT, 0) == ""
    second = writing.so_far(PLOT, 1)
    assert "Phong đẩy xe gỗ ra sân → Bà bước ra" in second and SIT not in second
    # The same room: nobody comes in again. Another place is set as before.
    assert "Vẫn ở nơi cũ" in second
    assert "Vẫn ở nơi cũ" not in writing.so_far(PLOT, 2)


@pytest.mark.parametrize(
    "line, known, found",
    [
        (
            "Lưỡi dao ấy sharper than any knife trong bếp",
            "",
            ["any", "knife", "sharper"],
        ),
        ("– Bà Six bảo con đi rồi", "", ["six"]),
        ("Ánh đèn trong tiệm Bakery tắt dần", "", ["bakery"]),
        ("Anh kéo chiếc vali, logo đã mờ", "chiếc vali có logo", []),
        ("Khuya, ngoe nguẩy quanh xoong nghi ngút khoai", "", []),
        ("She sharpened the knife and walked home", "", []),
    ],
)
def test_words_of_another_language_are_found_in_a_story(line, known, found):
    """Three of three stories had one (2026-12-30); a story in English is left alone."""
    rest = " và rồi mọi người lại ngồi xuống ăn cơm cùng nhau" * 9
    told = [line + ("" if line.startswith("She") else rest)]
    assert story_echo.strays(told, known) == found
