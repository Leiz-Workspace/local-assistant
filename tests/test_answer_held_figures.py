"""An answer states no date or sum that its file does not hold (ADR-233)."""

from datetime import date
from types import SimpleNamespace

from apps.harness.answer_denials import without_unheld_figures
from apps.harness.document_tools import PREVIEW_CUT, TEXT_CUT
from apps.harness.routes import answer_with_held_figures

TODAY = date(2026, 12, 27)


def test_list_items_with_unheld_figures_go():
    answer = (
        "Đã tạo tệp.\n- Ngân sách: 3.500.000 - 6.000.000 VNĐ\n- Ngày: 5/1/2027\n"
        "*Lưu ý: Trung thu là 15/9/2027.*"
    )
    shown = without_unheld_figures(answer, "Ngày 05/01/2027", TODAY)
    assert shown == "Đã tạo tệp.\n- Ngày: 5/1/2027"


def test_a_sentence_stays_and_the_user_is_told():
    answer = "Đơn xin nghỉ đến ngày 11/1/2027."
    shown = without_unheld_figures(answer, "đến ngày 10/01/2027", TODAY)
    assert shown.startswith(answer) and "11/1/2027 nêu ở trên không có" in shown


def test_held_figures_in_another_form_stay():
    known = "Giá 1,2 triệu đồng, ngày 5 tháng 1 năm 2027"
    for answer in (
        "- Giá: 1.200.000 đồng",
        "- Ngày 05/01/2027",
        "- Lập ngày 27/12/2026",
        "- Căn cứ Luật Thương mại 2005",
        "- Mã: fd223031-6aef-4951-b2d1-4eb53d886ca2",
        "- Điền số tiền (ví dụ: 5.000.000 đồng)",
    ):
        assert without_unheld_figures(answer, known, TODAY) is None


def _result(answer, text):
    seen = SimpleNamespace(state="completed", tool="doc.create_docx", text=text)
    return SimpleNamespace(answer=answer, artifacts=[1], observations=[seen])


def test_only_a_file_read_in_full_is_compared():
    answer = "Xong.\n- Giá: 5.000.000 đồng"
    whole = "Phần chữ trong tệp:\n  - Giá: ……"
    cut = whole + "\n" + TEXT_CUT
    asked = [{"role": "user", "content": "Tạo báo giá"}]
    assert answer_with_held_figures(_result(answer, whole), asked, TODAY) == "Xong."
    assert answer_with_held_figures(_result(answer, cut), asked, TODAY) is None
    cut = whole + "\n" + PREVIEW_CUT
    assert answer_with_held_figures(_result(answer, cut), asked, TODAY) is None
    asked[0]["content"] += " giá 5 triệu"
    assert answer_with_held_figures(_result(answer, whole), asked, TODAY) is None
