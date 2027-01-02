"""Prices said in thousands stand in full in the workbook (ADR-240 §6)."""

import asyncio
import datetime
import json
from types import SimpleNamespace

import pytest

from apps.harness import document_tools
from src.application.services import cost_sheet, plan_units

SALES = (
    "Tính doanh thu từng món: phở bán 140 tô giá 45 nghìn, bún chả 95 suất giá 50 nghìn, "
    "cơm rượu 60 hũ giá 20 nghìn. Món nào cao nhất?"
)


def item(name, quantity=None, price=None, amount=None):
    return dict(
        name=name, unit=None, quantity=quantity, price=price, amount=amount, note=None
    )


def bill(items, rows=(), priced=True):
    return dict(
        fits=True,
        language="vi",
        title="Doanh thu món ăn",
        item_title="Tên món",
        priced=priced,
        sections=[dict(name="", items=list(items))],
        rows=list(rows),
    )


def book(rows, title="Bảng", name="Bảng tính", **more):
    return dict(title=title, sheets=[dict(name=name, header=True, rows=rows, **more)])


def prices(found):
    return [one["price"] for one in cost_sheet.items_of(found)]


def sold(*each):
    counts = (140, 95, 60)
    return bill(
        [item(n, q, p) for n, q, p in zip(("Phở", "Bún chả", "Cơm rượu"), counts, each)]
    )


def test_prices_said_in_thousands_are_in_full():
    """Live 2027-01-02: the total said 12.250 for 12.250.000."""
    found = plan_units.bill_in_full(sold(45, 50, 20), SALES)
    assert prices(found) == [45000, 50000, 20000]
    assert [i["quantity"] for i in cost_sheet.items_of(found)] == [140, 95, 60]


def test_a_right_list_stays_as_it_is():
    right = sold(45000, 50000, 20000)
    assert plan_units.bill_in_full(right, SALES) == right
    assert plan_units.bill_in_full(sold(45, 50, None), "flights 45, hotel 50") == sold(
        45, 50, None
    )


@pytest.mark.parametrize(
    ("text", "given", "full"),
    [
        ("sơn 1,2 triệu, gạch 18 triệu", [1.2, 18], [1_200_000, 18_000_000]),
        ("sơn 1,5 triệu, gạch 500 nghìn", [1500, 500], [1_500_000, 500_000]),
        ("trà 45k, bánh 20k", [45, 20], [45_000, 20_000]),
        ("giá 45, 50 và 20 nghìn", [45, 50, 20], [45_000, 50_000, 20_000]),
        ("gia 45 nghin, 50 ngan", [45, 50], [45_000, 50_000]),
        # The same number may count something too.
        ("phở 45 tô giá 45 nghìn", [45], [45_000]),
    ],
)
def test_ways_to_say_an_amount(text, given, full):
    found = plan_units.bill_in_full(bill([item("x", 1, one) for one in given]), text)
    assert prices(found) == full


def test_an_advance_is_in_full_too():
    paid = dict(
        kind="already_paid", label="Tạm ứng", rate=None, of=None, amount=5, count=None
    )
    found = plan_units.bill_in_full(
        bill([item("Rạp", amount=12)], [paid], priced=False),
        "thuê rạp 12 triệu, đã tạm ứng 5 triệu",
    )
    assert found["rows"][0]["amount"] == 5_000_000
    assert cost_sheet.items_of(found)[0]["amount"] == 12_000_000


def table(head="Đơn giá", *more):
    return book(
        [
            ["Tên", "Số lượng", head, "Thành tiền"],
            ["Phở", 140, 45, {"formula": "=B2*C2"}],
            ["Bún chả", 95, {"value": 50, "number_format": "#,##0"}, "=B3*C3"],
            *more,
        ]
    )


def column(plan, at):
    return [
        row[at]["value"] if type(row[at]) is dict else row[at]
        for row in plan["sheets"][0]["rows"][1:]
    ]


def test_a_column_of_a_free_plan_is_in_full():
    found = plan_units.workbook_in_full(table(), SALES)
    assert column(found, 2) == [45000, 50000] and column(found, 1) == [140, 95]
    assert found["sheets"][0]["rows"][2][2]["number_format"] == "#,##0"


@pytest.mark.parametrize(
    "plan",
    [
        table("Đơn giá (nghìn đồng)"),
        table("Đơn giá", ["Ghi chú: đơn vị nghìn", None, None, None]),
        # 30 in a formula would be 30 đồng then.
        table("Đơn giá", ["Cơm rượu", 60, 20, "=B4*C4+20"]),
        # 140 was never a price.
        table("Đơn giá", ["Cơm rượu", 60, 140, "=B4*C4"]),
    ],
)
def test_a_free_plan_that_may_be_right_stays(plan):
    assert plan_units.workbook_in_full(plan, SALES) is plan


def same(rows, said, **more):
    plan = book(rows, **more)
    return plan_units.workbook_in_full(plan, said) is plan


BONUS = "Lập bảng thưởng: Mai 1 triệu, Dũng 2 triệu, Hạnh 3 triệu, có dòng tổng"


def test_only_amounts_change():
    """The number of a row, a rate and a count beside "3 triệu" are no money."""
    people = [("Mai", 1), ("Dũng", 2), ("Hạnh", 3)]
    right = [["STT", "Tên", "Thưởng"], *([n, who, n * 10**6] for who, n in people)]
    assert same(right, BONUS)
    short = book([["STT", "Tên", "Thưởng"], *([n, who, n] for who, n in people)])
    found = plan_units.workbook_in_full(short, BONUS)
    assert column(found, 0) == [1, 2, 3]
    assert column(found, 2) == [1_000_000, 2_000_000, 3_000_000]
    rate = {"value": 0.1, "number_format": "0%"}
    assert same(
        [["Hàng", "Giá", "Thuế suất"], ["Bút", 100_000, rate], ["Sách", 250_000, rate]],
        "bút giá 100 nghìn, sách giá 250 nghìn, VAT 10%",
    )
    days = [["Việc", "Số ngày"], ["Đi", 3], ["Ở", 2]]
    assert same(days, "đi 3 ngày hết 3 triệu, ở 2 ngày hết 2 triệu")


WAGES = "Mai lương ngày 320 nghìn làm 25 ngày, Dũng 360 nghìn 23 ngày, Mai đã tạm ứng 500 nghìn"


def test_all_amounts_of_a_workbook_change_or_none():
    titles = ["Tên", "Lương ngày", "Số ngày", "Tạm ứng", "Còn nhận"]
    rows = [
        ["Mai", 320, 25, 500, "=B2*C2-D2"],
        ["Dũng", 360, 23, None, "=B3*C3-D3"],
    ]
    found = plan_units.workbook_in_full(book([titles, *rows]), WAGES)
    assert column(found, 1) == [320_000, 360_000]
    assert column(found, 3) == [500_000, None] and column(found, 2) == [25, 23]
    # A sum typed in thousands would stand beside prices in full.
    assert same([["Món", "Giá", "Tiền"], ["Phở", 45, 6300], ["Bún", 50, 4750]], SALES)


def test_a_share_of_the_total_names_no_unit():
    rows = [
        ["Món", "Giá", "Số lượng", "Tỷ lệ (%)", "Thuế"],
        ["Phở", 45, 140, "=B2*C2/SUM(B2:B3)", "=B2*C2*0.1"],
        ["Bún chả", 50, 95, "=B3*C3/SUM(B2:B3)", "=B3*C3*0.1"],
    ]
    found = plan_units.workbook_in_full(book(rows, "Doanh thu quán Thủ Đô"), SALES)
    assert column(found, 1) == [45_000, 50_000]


def test_a_list_that_names_its_unit_stays():
    found = bill([item("Rạp", amount=12), item("Ăn", amount=30)], priced=False)
    found["item_title"] = "Khoản chi (triệu đồng)"
    said = "Dự toán đám cưới, đơn vị triệu đồng: rạp 12 triệu, ăn uống 30 triệu"
    assert plan_units.bill_in_full(found, said) == found
    abroad = bill([item("Khách sạn", 5, 120), item("Ăn", 5, 25)])
    said = "tính bằng USD, tỷ giá 25 nghìn: khách sạn 120 USD 5 đêm, ăn 25 USD 5 ngày"
    assert plan_units.bill_in_full(abroad, said) == abroad


def listed(monkeypatch, answer, wish, *before):
    """The rows of the cost list made of CORE's ``answer``, after the turns ``before``."""

    class Planner:
        async def plan(self, messages, **_):
            return json.dumps(answer), {}

    monkeypatch.setattr(document_tools, "planner", lambda tools: Planner())
    now = datetime.datetime(2027, 1, 2, 9, 0, tzinfo=datetime.timezone.utc)
    roles = ("user", "assistant")
    call = SimpleNamespace(
        identifier="1",
        name="xlsx",
        argument=wish,
        owner_text=wish,
        messages=[
            *(dict(role=roles[n % 2], content=text) for n, text in enumerate(before)),
            dict(role="user", content=wish),
        ],
        evidence=(),
    )
    tools = SimpleNamespace(clock=lambda: now)
    made = asyncio.run(document_tools.cost_plan(tools, call))
    return made and made[0]["sheets"][0]["rows"][1:]


WISH = "Làm tệp Excel từ kết quả đó, có dòng tổng và biểu đồ cột"


def test_a_file_from_the_answer_before_has_full_prices(monkeypatch):
    """The prices stand only in the message before, which the list was made from."""
    rows = listed(
        monkeypatch, sold(45, 50, 20), WISH, SALES, "Phở: 6.300.000 đồng, cao nhất"
    )
    assert [row[3]["value"] for row in rows[:3]] == [45000, 50000, 20000]


def test_the_unit_said_once_keeps_every_price(monkeypatch):
    wish = (
        "Báo giá trà 140 gói, bánh 95 hộp, sữa 60 lốc, giá lần lượt 45, 50 và 20 nghìn"
    )
    rows = listed(monkeypatch, sold(45, 50, 20), wish)
    assert [row[3]["value"] for row in rows[:3]] == [45000, 50000, 20000]


def test_amounts_worked_out_before_are_kept(monkeypatch):
    """Live 2027-01-02: what three firms come to stood only in the reply, and was left out."""
    answer = bill(
        [item("Hãng A", amount=3_500_000), item("Hãng B", amount=3.55)], priced=False
    )
    said = (
        "Thuê xe 5 ngày: hãng A 700 nghìn một ngày, hãng B 650 nghìn cộng phí 300 nghìn"
    )
    reply = "Hãng A: 3.500.000 đồng. Hãng B: 3,55 triệu đồng."
    rows = listed(monkeypatch, answer, WISH, said, reply)
    assert [row[2]["value"] for row in rows[:2]] == [3_500_000, 3_550_000]
    # A request with amounts of its own is no order for those of the reply.
    fresh = "Làm Excel: hãng A 700 nghìn, hãng B 650 nghìn"
    assert listed(monkeypatch, answer, fresh, said, reply) is None


PRINT = "in 1000 tờ rơi giá 500 một tờ, thuê loa 500 nghìn, có tổng"


@pytest.mark.parametrize(
    ("given", "said"),
    [
        # A price of 500 đồng beside an amount in full.
        ([500, 500_000], PRINT),
        # Two units in one list add up to nothing.
        ([45, 50, 20], "phở giá 45, bún chả giá 50, cơm rượu giá 20 nghìn"),
        ([45, 50, 120], "áo 45 tệ, túi 50 tệ, giày 120 tệ, phí ship 50 nghìn"),
    ],
)
def test_a_list_that_would_mix_units_stays(given, said):
    right = bill([item("x", 1, one) for one in given])
    assert plan_units.bill_in_full(right, said, said) == right


def test_a_bare_price_is_no_amount_of_an_older_question():
    older = "Thưởng Tết 500 nghìn hay 800 nghìn?"
    wish = "kẹo 200 cái giá 500, bánh 100 cái giá 800, có tổng"
    sweets = bill([item("Kẹo", 200, 500), item("Bánh", 100, 800)])
    assert plan_units.bill_in_full(sweets, f"{older}\n{wish}", wish) == sweets


@pytest.mark.parametrize(
    "said",
    [
        "phở 45 nghìn 140 tô, bún chả 50 nghìn 95 suất, cơm rượu 20 nghìn 60 hũ",
        f"Tỷ giá USD hôm nay?\n{SALES}",
        f"{SALES}\nPhở: $140 \\times 45.000 = 6.300.000$ đồng",
    ],
)
def test_prices_are_found_beside_other_words(said):
    found = plan_units.bill_in_full(sold(45, 50, 20), said, WISH)
    assert prices(found) == [45_000, 50_000, 20_000]


PRIZES = "giải nhất 3.000.000, giải nhì 2.000.000, giải ba 1.000.000, mỗi giải hai em"


@pytest.mark.parametrize(
    ("titles", "rows", "said"),
    [
        (["Hạng", "Số em", "Tiền"], [[1, 2, 3_000_000], [2, 2, 2_000_000]], PRIZES),
        (
            ["Hàng", "Giá", "VAT"],
            [["Bút", 100_000, 0.1], ["Sổ", 250_000, 0.1]],
            "VAT 10%: bút 100.000, sổ 250.000",
        ),
        (["Hàng", "Giá", "VAT"], [["Bút", 45, 0.1]], "VAT 10%, bút 45 nghìn, bàn 2 tr"),
        (["Món", "Giá (1000 VNĐ)"], [["Phở", 45], ["Bún", 50]], SALES),
        (["Dish", "Price (thousand VND)"], [["Phở", 45], ["Bún", 50]], SALES),
        (["Món", "Giá", "Tiền"], [["Phở", 45, "=B2*140*1000"]], SALES),
    ],
)
def test_figures_that_are_right_stay(titles, rows, said):
    found = plan_units.workbook_in_full(book([titles, *rows]), said)
    if titles[-1] == "VAT":
        assert {row[2] for row in found["sheets"][0]["rows"][1:]} == {0.1}
    else:
        assert found["sheets"][0]["rows"][1:] == rows


def test_a_sheet_without_titles_is_not_left_behind():
    plan = book([["Khoản", "Tiền"], ["Trại hè", 12], ["Áo", 30]])
    rows = [["Quỹ đầu năm", 50], ["Còn lại", "=B1-SUM('Bảng tính'!B2:B3)"]]
    plan["sheets"].append(dict(name="Tóm tắt", header=False, rows=rows))
    said = "quỹ 50 triệu, trại hè 12 triệu, áo lớp 30 triệu"
    assert plan_units.workbook_in_full(plan, said) is plan


def test_counts_before_a_price_are_kept(monkeypatch):
    wish = "Báo giá áo lớp size S, M, L số lượng lần lượt 10, 15, 20, 120 nghìn một áo"
    shirts = [item(f"Áo {s}", q, 120_000) for s, q in zip("SML", (10, 15, 20))]
    rows = listed(monkeypatch, bill(shirts), wish)
    assert [row[2] for row in rows[:3]] == [10, 15, 20]


def test_one_figure_said_in_two_units():
    said = "nước 50 chai giá 5 nghìn, khăn 50 cái giá 20 nghìn, thuê sân 20 triệu"
    court = [item("Nước", 50, 5), item("Khăn", 50, 20), item("Thuê sân", 1, 20)]
    found = plan_units.bill_in_full(bill(court), said, said)
    assert prices(found) == [5_000, 20_000, 20_000_000]
    rows = [["Khoản", "Tiền"], ["Nước", 5], ["Khăn", 20], ["Thuê sân", 20]]
    assert same(rows, said)


def test_a_price_before_a_count_is_kept(monkeypatch):
    wish = "Doanh thu: phở 45 nghìn 140 tô, bún chả 50 nghìn 95 suất, cơm rượu 20 nghìn 60 hũ"
    rows = listed(monkeypatch, sold(45, 50, 20), wish)
    assert [row[3]["value"] for row in rows[:3]] == [45_000, 50_000, 20_000]


def test_a_result_core_worked_out_stops_nothing():
    """Measured 2027-01-02: 3,4 for the reserve left the prices at 2,5, 6 and 4."""

    def row(kind, label, amount, rate=None):
        return dict(
            kind=kind, label=label, rate=rate, of=None, amount=amount, count=None
        )

    rows = [
        row("subtotal", "Tổng", 34),
        row("reserve", "Dự phòng", 3.4, 10),
        row("total", "Tổng cộng", 37.4),
    ]
    things = [item("Bàn ghế", 4, 2.5, 10), item("Tủ", 2, 6, 12), item("Giường", 3, 4)]
    said = "4 bộ bàn ghế giá 2,5 triệu, 2 tủ giá 6 triệu, 3 giường giá 4 triệu"
    wish = "Lập bảng Excel từ các số đó, thêm dòng dự phòng 10%"
    found = plan_units.bill_in_full(bill(things, rows), f"{said}\n{wish}", wish)
    assert prices(found) == [2_500_000, 6_000_000, 4_000_000]


def test_thousands_written_with_a_dot_are_in_full():
    """Measured 2027-01-02: "3.500 nghìn đồng" of the reply stood as 3500."""
    reply = "Hãng A: 3.500 nghìn đồng, hãng B: 4.750 nghìn đồng, hãng C: 2,5 triệu"
    assert plan_units.short_amounts(reply) == {3_500_000, 4_750_000, 2_500_000}
    things = [item("Hãng A", 1, 3500), item("Hãng B", 1, 4750)]
    found = plan_units.bill_in_full(bill(things), reply, "Làm Excel từ kết quả đó")
    assert prices(found) == [3_500_000, 4_750_000]


def test_what_comes_of_a_price_in_thousands_says_so():
    titles = ["Tên", "Lương ngày (nghìn đồng)", "Số ngày", "Tổng lương"]
    rows = [[n, a, 20, {"formula": f"=B{i}*C{i}"}] for i, (n, a) in PEOPLE]
    plan = dict(title="Bảng", sheets=[dict(name="Bảng", rows=[titles, *rows])])
    found = plan_units.with_units_told(plan)
    assert found["sheets"][0]["rows"][0][3] == "Tổng lương (nghìn đồng)"
    assert plan_units.with_units_told(found) is found
    for title in ("Lương ngày", "Lương ngày (VNĐ)"):
        titles[1] = title
        assert plan_units.with_units_told(plan) is plan
    titles[1], titles[3] = "Lương ngày (nghìn đồng)", "Tổng lương (đồng)"
    assert plan_units.with_units_told(plan) is plan


PEOPLE = list(enumerate([("Mai", 320), ("Dũng", 360)], 2))


@pytest.mark.parametrize("label", ["Tổng tiền thuê xe", "Tổng tiền thuê xe (ngàn VNĐ)"])
def test_amounts_of_the_reply_cut_to_thousands_are_in_full(label):
    """Measured 2027-01-02: 3500 was no figure of the reply, so its cell was left empty."""
    total = dict(kind="total", label=label, rate=None, of=None, amount=None, count=None)
    cut = bill([item("Hãng A", 1, 3500), item("Hãng B", 1, 4750)], [total])
    wish = "Làm tệp Excel từ kết quả đó"
    reply = "Hãng A: 3.500.000 VNĐ, hãng B: 4.750.000 VNĐ"
    found = plan_units.bill_in_full(cut, reply, wish)
    assert prices(found) == [3_500_000, 4_750_000]
    assert found["rows"][0]["label"] == "Tổng tiền thuê xe"
    reply = "Hãng A: 3.500 nghìn đồng, hãng B: 4.750 nghìn đồng. So sánh: 3.500 < 4.750"
    found = plan_units.bill_in_full(cut, reply, wish)
    # Under its unit the figure of the reply is right as it is.
    unit = 1 if "ngàn" in label else 1000
    assert prices(found) == [3500 * unit, 4750 * unit]


def test_a_price_in_dong_beside_a_short_amount_stays():
    said = "In 1000 tờ rơi giá 3.500 đồng một tờ, thuê loa 3.500 nghìn đồng"
    things = [item("Tờ rơi", 1000, 3500), item("Loa", 1, 3_500_000)]
    assert prices(plan_units.bill_in_full(bill(things), said, said)) == [
        3500,
        3_500_000,
    ]


def free(titles, *rows):
    return dict(title="Bảng", sheets=[dict(name="Bảng", rows=[titles, *rows])])


@pytest.mark.parametrize(
    ("said", "titles", "rows"),
    [
        (
            "Lập bảng áo size S, M số lượng lần lượt 10, 15, 120 nghìn một áo",
            ["Size", "Số lượng", "Thành tiền"],
            [["S", 10, "=B2*120000"], ["M", 15, "=B3*120000"]],
        ),
        (
            "mua hai cái bàn giá 3 triệu, ba cái ghế giá 2 triệu",
            ["Hàng", "Số lượng", "Thành tiền"],
            [["Bàn", 2, "=B2*3000000"], ["Ghế", 3, "=B3*2000000"]],
        ),
        (
            "doanh thu theo quý, đơn vị trđ: quý 1 120 triệu, quý 2 150 triệu",
            ["Kỳ", "Doanh thu (trđ)"],
            [["Quý 1", 120], ["Quý 2", 150]],
        ),
    ],
)
def test_counts_and_sheets_that_say_their_unit_stay(said, titles, rows):
    """Found by review 2027-01-02: ten shirts became ten thousand."""
    plan = free(titles, *rows)
    assert plan_units.workbook_in_full(plan, said, said) == plan


@pytest.mark.parametrize(
    "unit", ["trđ", "Trđ", "ngđ", "nghìnđ", "kVNĐ", "tr.đ", "nghìn"]
)
def test_a_unit_in_short_is_a_unit(unit):
    assert plan_units.UNIT_SAID.search(f"Doanh thu ({unit})")


def test_ranks_rates_and_goods_beside_short_prices():
    said = "giải nhất 3 triệu, giải nhì 2 triệu"
    plan = free(["Giải", "Hạng", "Tiền thưởng"], ["Nhất", 1, 3], ["Nhì", 2, 2])
    rows = plan_units.workbook_in_full(plan, said, said)["sheets"][0]["rows"]
    assert rows[1:] == [["Nhất", 1, 3_000_000], ["Nhì", 2, 2_000_000]]
    said = "Bảng giá bút 100 nghìn, sổ 250 nghìn, có cột VAT"
    plan = free(["Hàng", "Giá", "VAT"], ["Bút", 100, 0.1], ["Sổ", 250, 0.1])
    rows = plan_units.workbook_in_full(plan, said, said)["sheets"][0]["rows"]
    assert rows[1:] == [["Bút", 100_000, 0.1], ["Sổ", 250_000, 0.1]]
    said = "bảng giá tivi 4K 2 cái giá 12 triệu, loa 3 cái giá 4 triệu"
    plan = free(["Hàng", "Số lượng", "Giá"], ["Tivi 4K", 2, 12], ["Loa", 3, 4])
    rows = plan_units.workbook_in_full(plan, said, said)["sheets"][0]["rows"]
    assert [row[2] for row in rows[1:]] == [12_000_000, 4_000_000]


def test_a_price_worked_out_is_not_the_amount_of_another_item():
    said = "Dự toán Excel: 10 cuốn vở hết 150 nghìn, thuê xe 15 triệu, có tổng"
    things = [item("Vở", 10, 15_000), item("Thuê xe", 1, 15_000_000)]
    found = plan_units.bill_in_full(bill(things), said, said)
    assert prices(found) == [15_000, 15_000_000]


def test_a_share_and_a_day_do_not_stop_the_prices():
    said = "Dự toán Excel: rạp 12 triệu, cỗ 30 triệu, chia đều cho 10 người"
    each = dict(
        kind="per_unit", label="Mỗi người", rate=None, of=None, amount=4.2, count=10
    )
    things = [item("Rạp", 1, 12), item("Cỗ", 1, 30)]
    found = plan_units.bill_in_full(bill(things, [each]), said, said)
    assert prices(found) == [12_000_000, 30_000_000]
    said = "phở bán 140 tô giá 45 nghìn, cơm rượu 60 hũ giá 20 nghìn"
    things = [item("Phở", 140, 45), item("Cơm rượu", 60, 20)]
    for wish in ("gửi trước ngày 20", "chia đều cho 20 người"):
        wish = f"Làm tệp Excel từ kết quả đó, {wish}"
        found = plan_units.bill_in_full(bill(things), f"{said}\n{wish}", wish)
        assert prices(found) == [45_000, 20_000]


def test_the_same_figure_in_two_units():
    said = "Dự toán: 5 triệu thuê sân, 5 nghìn một chai nước 50 chai"
    things = [item("Thuê sân", 1, 5), item("Nước", 50, 5)]
    found = plan_units.bill_in_full(bill(things), said, said)
    assert prices(found) == [5_000_000, 5_000]
    said = "nước 50 chai giá 5 nghìn, sân bóng thuê 5 triệu"
    things = [item("Nước", 50, 5), item("Thuê sân bóng", 1, 5)]
    found = plan_units.bill_in_full(bill(things), said, said)
    assert prices(found) == [5_000, 5_000_000]
    things = [item("Nước", 50, 5), item("Mặt bằng", 1, 5)]
    # Nothing tells which 5 is meant: the list stays as it was.
    assert prices(plan_units.bill_in_full(bill(things), said, said)) == [5, 5]


def test_a_formula_of_the_reply_is_no_dollar():
    """Measured 2027-01-02: "= 3.550$ nghìn đồng" was read as no amount, or as dollars."""
    reply = (
        "Hãng A: $700 \\times 5 = 3.500$ nghìn đồng.\n"
        "Hãng B: $650 \\times 5 + 300 = 3.550$ nghìn đồng."
    )
    assert {3_500_000, 3_550_000} <= plan_units.short_amounts(reply)
    wish = "Làm tệp Excel từ kết quả đó"
    things = [
        dict(item("Hãng A", 5, 700_000), amount=3_500_000),
        dict(item("Hãng B", 5, 650_000), amount=3550),
    ]
    found = plan_units.bill_in_full(dict(bill(things), priced=False), reply, wish)
    assert cost_sheet.shown_amounts(found) == [3_500_000, 3_550_000]
    reply = "Hãng A: $700.000 \\times 5 = 3.500.000$ đồng. $3.500.000$ (A) là rẻ nhất."
    assert not plan_units.is_foreign(reply, wish)
    assert plan_units.is_foreign("flights $45-$50, hotel $120", wish)


def test_an_empty_amount_is_taken_from_its_own_line_of_the_answer():
    """Measured 2027-01-02: two of three totals stood, and the cell of company B was empty."""
    reply = (
        "*   **Hãng A:** $700.000 \\times 5 = 3.500.000$ VNĐ.\n"
        "*   **Hãng B:** $(650.000 + 300.000) \\times 5 = 4.750.000$ VNĐ."
    )
    things = [
        dict(item("Hãng A", None, None), amount=3_500_000),
        dict(item("Hãng B", None, None), amount=None),
    ]
    found = plan_units.with_answers(dict(bill(things), priced=False), reply)
    assert cost_sheet.shown_amounts(found) == [3_500_000, 4_750_000]
    things[0]["amount"] = 700_000
    plain = dict(bill(things), priced=False)
    assert plan_units.with_answers(plain, reply) == plain


def test_an_average_of_each_item_is_no_sum():
    """Measured 2027-01-02: "Trung bình mỗi hãng" stood beside the sum of the three."""
    row = dict(kind="total", rate=None, of=None, amount=None, count=None)
    things = [item("Hãng A", amount=3_500_000), item("Hãng B", amount=4_500_000)]

    def last(label):
        plan = bill(things, [dict(row, label=label)], priced=False)
        found = cost_sheet.workbook(dict(plan, item_title="Hãng"))
        return [
            getattr(cell, "get", dict().get)("formula") or value
            for cell in found["sheets"][0]["rows"][-1]
            if (value := cell) is not None
        ][-1]

    assert last("Trung bình mỗi hãng") == "=SUM(C2:C3)/2"
    assert last("Trung bình mỗi người") == "=SUM(C2:C3)"
    assert last("Chi phí bình quân mỗi hãng") == "=SUM(C2:C3)/2"
    for label in ("Tổng chi trung bình mỗi tháng", "Số tiền cần chuẩn bị ít nhất"):
        assert last(label) == "=SUM(C2:C3)", label
    assert last("Giá rẻ nhất") == "=MIN(C2:C3)"
    assert last("Hãng đắt nhất") == "=MAX(C2:C3)"
    off = dict(row, kind="discount", label="Chiết khấu", rate=10)
    plan = bill(things, [off, dict(row, label="Giá thấp nhất")], priced=False)
    rows = cost_sheet.workbook(plan)["sheets"][0]["rows"]
    assert "MIN" not in rows[-1][2]["formula"]
    both = [dict(row, label="Tổng cộng"), dict(row, label="Trung bình mỗi hãng")]
    plan = dict(bill(things, both, priced=False), item_title="Tên hãng")
    rows = cost_sheet.workbook(plan)["sheets"][0]["rows"]
    assert [one[2]["formula"] for one in rows[-2:]] == ["=SUM(C2:C3)", "=C4/2"]


def test_a_line_about_something_else_answers_nothing():
    """Review 2027-01-02: a difference, or the whole sum, became the price of an item."""
    reply = (
        "Hãng A: 700.000 × 5 = 3.500.000 đồng.\nHãng B: trọn gói 4.750.000 đồng.\n"
        "Hãng B đắt hơn: 4.750.000 − 3.500.000 = 1.250.000 đồng.\n"
        "Tổng (chưa tính hãng C) = 8.250.000 đồng"
    )
    assert plan_units.answered("Hãng A", reply) == 3_500_000
    assert plan_units.answered("Hãng B", reply) is None
    assert plan_units.answered("Hãng C", reply) is None


def test_the_price_of_one_out_of_a_said_sum_lacks_no_unit():
    """Review 2027-01-02: ten exercise books for 150 nghìn came to 150 triệu."""
    wish = "Quỹ lớp có 15 triệu, mua 10 cuốn vở hết 150 nghìn, 20 cây bút giá 3 nghìn"
    plan = bill([item("Vở", 10, 15_000), item("Bút", 20, 3000)])
    assert prices(plan_units.bill_in_full(plan, wish, wish)) == [15_000, 3000]


@pytest.mark.parametrize("place", ["khách sạn Tây Đô", "25 Yên Phụ", "Đô Lương"])
def test_a_place_is_no_currency(place):
    """Review 2027-01-02: a hotel in the city of Tây Đô kept its prices at 45."""
    wish = f"Báo giá tiệc ở {place}: phở 140 tô giá 45 nghìn, bún 95 suất giá 50 nghìn"
    plan = bill([item("Phở", 140, 45), item("Bún", 95, 50)])
    assert prices(plan_units.bill_in_full(plan, wish, wish)) == [45_000, 50_000]


def test_a_price_of_some_dong_beside_thousands_stays():
    """Review 2027-01-02: photocopies at 500 đồng came to 500.000 đồng each."""
    wish = (
        "Lập báo giá Excel: photo 200 tờ giá 500 đồng, thuê loa 500 nghìn, có tổng cộng"
    )
    plan = bill([item("Photo", 200, 500), item("Thuê loa", 1, 500_000)])
    assert prices(plan_units.bill_in_full(plan, wish, wish)) == [500, 500_000]


def test_a_sum_worked_out_in_thousands_counts_nothing():
    """Measured 2027-01-02: "650 * 5 + 300 = 3550 nghìn" left 700, 650 and 900 in the sheet."""
    reply = (
        "Hãng A: 700 nghìn × 5 = 3.500 nghìn. Hãng B: 650 nghìn một ngày, phí 300 nghìn: "
        "(650 * 5) + 300 = 3550 nghìn."
    )
    rows = [["Hãng", "Giá mỗi ngày", "Phí"], ["A", 700, 0], ["B", 650, 300]]
    found = plan_units.workbook_in_full(
        book(rows), reply, "Làm tệp Excel từ kết quả đó"
    )
    assert found["sheets"][0]["rows"][1:] == [
        ["A", 700_000, 0],
        ["B", 650_000, 300_000],
    ]
