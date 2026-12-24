"""Units the model adds to chart titles without any source (ADR-230 §21)."""

import io

import openpyxl
import pytest

from apps.harness.chart_units import without_invented_units

HEAD = "import matplotlib.pyplot as plt\nfig, ax = plt.subplots()\n"
CSV = [("a.csv", "thang,doanh_thu\n1,120\n".encode())]


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("ax.set_ylabel('Doanh thu (VNĐ)')", "ax.set_ylabel('Doanh thu')"),
        ('plt.ylabel("Doanh thu (triệu đồng)")', 'plt.ylabel("Doanh thu")'),
        ("plt.title(label='Bán (USD) năm nay')", "plt.title(label='Bán năm nay')"),
        ("ax.set_ylabel('Doanh thu (đơn vị tiền)')", "ax.set_ylabel('Doanh thu')"),
        ("ax.set_ylabel('Tỷ lệ (%)')", None),
        ("ax.set_xlabel('Tháng (2026)')", None),
        ("ax.set_title('Doanh thu (theo tháng)')", None),
        ("print('Doanh thu (VNĐ)')", None),
        ("v = [x / 1e6 for x in v]\nax.set_ylabel('Doanh thu (triệu)')", None),
    ],
)
def test_only_an_unsourced_unit_goes(line, expected):
    code = without_invented_units(HEAD + line, CSV, ["Vẽ biểu đồ doanh thu"])
    assert code == HEAD + (expected or line)


@pytest.mark.parametrize(
    "said", ["Vẽ biểu đồ, đơn vị đồng", "ve bieu do, don vi VND", "Số tính bằng vnđ"]
)
def test_a_unit_the_user_gave_stays(said):
    code = HEAD + "ax.set_ylabel('Doanh thu (VNĐ)')"
    assert without_invented_units(code, CSV, [said]) == code


def test_a_unit_of_the_sheet_stays_and_an_unread_file_changes_nothing():
    code = HEAD + "ax.set_ylabel('Doanh thu (đồng)')"
    for header, number_format, kept in (
        ("Doanh thu", "General", False),
        ("Doanh thu (đồng)", "General", True),
        ("Doanh thu", '#,##0 "đ"', True),
    ):
        book = openpyxl.Workbook()
        book.active.append([header])
        book.active.append([120])
        book.active["A2"].number_format = number_format
        data = io.BytesIO()
        book.save(data)
        done = without_invented_units(code, [("a.xlsx", data.getvalue())], [])
        assert (done == code) is kept, header
    assert without_invented_units(code, [("a.pdf", b"%PDF")], []) == code
    assert without_invented_units(code, [("a.xlsx", b"broken")], []) == code
