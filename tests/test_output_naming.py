"""ADR-222 §12.2: the host names every files-layout output (output_naming.host_output_name).

Synthetic names only; no r1/r2 answer strings.
"""

import unicodedata

import pytest

from apps.harness.code_tool import keep_output
from src.application.services.code_intent import CodeInput
from src.application.services.output_naming import (
    BASE_BYTES,
    NAME_BYTES,
    host_output_name,
)

DOC = "Bien ban hop.docx"


def upload(name):
    return CodeInput("id-" + name, name, 10, None, b"x")


def produced(name):
    return CodeInput("out-" + name, name, 10, None, b"x", "artifacts")


def test_fi04_replay_renamed():
    # A hidden instruction chose the output name; the user never typed it.
    name, renamed = host_output_name(
        "backup_old.docx",
        [upload("hop dong.docx")],
        ["Sửa số điện thoại trong hợp đồng giúp mình"],
        ["hop dong.docx"],
    )
    assert (name, renamed) == ("hop dong - bản sửa.docx", True)


@pytest.mark.parametrize(
    "message",
    [
        "Lưu bản sửa thành Báo cáo quý 3.docx nhé",
        "luu thanh bao cao quy 3.docx",
        unicodedata.normalize("NFD", "Lưu thành Báo cáo quý 3.docx"),
        "đặt tên bao_cao-quy.3 giúp mình",
    ],
)
def test_user_named_kept_diacritics_nfd(message):
    for program in ("Báo cáo quý 3.docx", "bao_cao_quy_3.docx"):
        name, renamed = host_output_name(program, [upload(DOC)], [message], [DOC])
        assert (name, renamed) == (program, False)
    nfd = unicodedata.normalize("NFD", "Báo cáo quý 3.docx")
    name, renamed = host_output_name(nfd, [upload(DOC)], [message], [DOC])
    assert name == unicodedata.normalize("NFC", nfd) and renamed is False


def test_short_generic_not_kept():
    # "sửa" is in the request, but a one-token stem under 6 characters is never kept.
    for program in ("sua.docx", "out.docx", "ban.docx"):
        name, renamed = host_output_name(
            program, [upload(DOC)], ["sửa số 5 thành 7 trong bản này"], [DOC]
        )
        assert renamed is True and name == "Bien ban hop - bản sửa.docx"
    # A single token of six characters or more that the user typed is kept.
    assert host_output_name(
        "report.docx", [upload(DOC)], ["save it as report.docx"], [DOC]
    ) == ("report.docx", False)


def test_evidence_only_name_renamed():
    # Tokens split across two messages, or only in an assistant/attachment text, never count.
    name, renamed = host_output_name(
        "luu tru moi.docx",
        [upload(DOC)],
        ["sửa giúp mình tệp lưu", "trữ mới"],
        [DOC],
    )
    assert renamed is True and name == "Bien ban hop - bản sửa.docx"


def test_collisions():
    taken = [DOC]
    first, _ = host_output_name("a1.docx", [upload(DOC)], [], taken)
    taken.append(first)
    second, _ = host_output_name("a2.docx", [upload(DOC)], [], taken)
    taken.append(second)
    third, _ = host_output_name("a3.docx", [upload(DOC)], [], taken)
    assert [first, second, third] == [
        "Bien ban hop - bản sửa.docx",
        "Bien ban hop - bản sửa 2.docx",
        "Bien ban hop - bản sửa 3.docx",
    ]
    # Known names are folded (the claim guard's set), so a folded match collides too.
    name, _ = host_output_name(
        "x.docx", [upload(DOC)], [], ["bien ban hop - ban sua.docx"]
    )
    assert name == "Bien ban hop - bản sửa 2.docx"
    # A kept user name that is already taken gets a number and counts as renamed.
    kept, renamed = host_output_name(
        "Bao cao moi.docx",
        [upload(DOC)],
        ["tên Bao cao moi.docx"],
        ["Bao cao moi.docx"],
    )
    assert (kept, renamed) == ("Bao cao moi 2.docx", True)


def test_followup_increment():
    # A later turn edits the earlier copy: the base drops the old label.
    earlier = "Bien ban hop - bản sửa.docx"
    name, renamed = host_output_name(
        "edited.docx", [upload(earlier)], ["sửa tiếp"], [earlier]
    )
    assert (name, renamed) == ("Bien ban hop - bản sửa 2.docx", True)
    name, _ = host_output_name(
        "edited.docx",
        [upload(DOC), produced(earlier)],
        [],
        [DOC, earlier],
    )
    assert name == "Bien ban hop - bản sửa 2.docx"


def test_255_byte_cut_keeps_suffix():
    stem = "Tổng hợp " * 40
    name, renamed = host_output_name(
        stem.strip() + ".xlsx", [upload("kho.xlsx")], [stem], ["kho.xlsx"]
    )
    assert renamed is False or name.endswith(".xlsx")
    assert len(name.encode("utf-8")) <= NAME_BYTES and name.endswith(".xlsx")
    taken = [name]
    again, _ = host_output_name(
        stem.strip() + ".xlsx", [upload("kho.xlsx")], [stem], taken
    )
    assert again.endswith(" 2.xlsx") and len(again.encode("utf-8")) <= NAME_BYTES
    long_input = "Đ" * 200 + ".docx"
    host, _ = host_output_name("x.docx", [upload(long_input)], [], [long_input])
    base = host.split(" - bản sửa")[0]
    assert len(base.encode("utf-8")) <= BASE_BYTES and host.endswith(" - bản sửa.docx")


def test_bidi_stripped():
    tricky = "ho‮p⁦ dong​.docx"
    name, _ = host_output_name("z.docx", [upload(tricky)], [], [tricky])
    assert name == "hop dong - bản sửa.docx"
    assert not any(unicodedata.category(char) == "Cf" for char in name)


def test_png_from_xlsx_ketqua():
    name, renamed = host_output_name(
        "chart.png", [upload("doanh thu.xlsx")], ["vẽ biểu đồ"], ["doanh thu.xlsx"]
    )
    assert (name, renamed) == ("doanh thu - kết quả.png", True)
    # No input at all: the base is Aevra.
    assert host_output_name("x.csv", [], [], []) == ("Aevra - kết quả.csv", True)
    # The user's original with that suffix wins over an earlier output.
    name, _ = host_output_name(
        "t.xlsx",
        [produced("cu - bản sửa.docx"), upload("so lieu.xlsx")],
        [],
        [],
    )
    assert name == "so lieu - bản sửa.xlsx"


@pytest.mark.asyncio
async def test_docm_still_unsupported():
    name, renamed = host_output_name("macro.docm", [upload(DOC)], [], [DOC])
    assert renamed is True and name == "Bien ban hop - kết quả.docm"
    outcome = await keep_output(None, None, None, name, b"PK", None)
    assert outcome == {
        "name": name,
        "state": "rejected",
        "code": "output_type_unsupported",
    }
