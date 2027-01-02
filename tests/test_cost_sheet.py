"""Cost lists and quotations whose rows CORE names and whose sums the host writes."""

import asyncio
import datetime
import json
import re
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import document_tools
from apps.harness.chat_tools import ToolCall
from src.application.services import cost_sheet
from src.application.services.office_plan_contract import validate_plan


def item(name, unit=None, quantity=None, price=None, amount=None, note=None):
    return dict(
        name=name, unit=unit, quantity=quantity, price=price, amount=amount, note=note
    )


def row(kind, label, rate=None, amount=None, count=None):
    return dict(kind=kind, label=label, rate=rate, amount=amount, count=count)


def bill(items, rows, priced=False, language="vi", **sections):
    parts = sections or {"": items}
    return dict(
        fits=True,
        language=language,
        title="Dự toán hội thi",
        item_title="Hạng mục" if language == "vi" else "Item",
        priced=priced,
        sections=[dict(name=name, items=rows_) for name, rows_ in parts.items()],
        rows=rows,
    )


def cells(plan):
    return plan["sheets"][0]["rows"]


def amounts(plan):
    """The value of every amount cell, worked out from the formulas alone."""
    rows, known = cells(plan), {}

    def value(name):
        letters, number = re.fullmatch(r"([A-Z]+)(\d+)", name).groups()
        cell = rows[int(number) - 1][ord(letters) - 65]
        if type(cell) is dict and "formula" in cell:
            return known.setdefault(name, work(cell["formula"][1:]))
        cell = cell.get("value") if type(cell) is dict else cell
        return cell if type(cell) in (int, float) else 0

    def work(formula):
        formula = re.sub(
            r"SUM\(([A-Z])(\d+):[A-Z](\d+)\)",
            lambda m: str(
                sum(value(f"{m[1]}{n}") for n in range(int(m[2]), int(m[3]) + 1))
            ),
            formula,
        )
        formula = re.sub(r"[A-Z]+\d+", lambda m: str(value(m[0])), formula)
        return eval(re.sub(r"([\d.]+)%", r"(\1/100)", formula), {"__builtins__": {}})

    column = max(
        place
        for place, title in enumerate(rows[0])
        if title in ("Số tiền", "Thành tiền", "Amount")
    )
    return {
        (cell["value"] if type(cell := line[1]) is dict else cell): round(
            value(f"{chr(65 + column)}{number}"), 2
        )
        for number, line in enumerate(rows, 1)
        if number > 1
    }


def test_reserve_and_total_of_plain_amounts():
    plan = cost_sheet.workbook(
        bill(
            [item("Giải thưởng", amount=1000000), item("Trang trí", amount=500000)],
            [row("reserve", "Dự phòng", rate=10), row("total", "Tổng cộng")],
        )
    )
    found = amounts(plan)
    assert found["Dự phòng (10%)"] == 150000
    assert found["Tổng cộng"] == 1650000
    validate_plan("xlsx", plan)


def test_discount_then_tax_then_share():
    plan = cost_sheet.workbook(
        bill(
            [item("Áo", "cái", 3, 120000), item("Tất", "đôi", 5, 15000)],
            [
                row("subtotal", "Tạm tính"),
                row("discount", "Giảm giá 10%", rate=10),
                row("tax", "VAT", rate=8),
                row("total", "Tổng thanh toán"),
                row("per_unit", "Mỗi người", count=5),
            ],
            priced=True,
        )
    )
    found = amounts(plan)
    assert cells(plan)[0] == [
        "STT",
        "Hạng mục",
        "Đơn vị",
        "Số lượng",
        "Đơn giá",
        "Thành tiền",
    ]
    assert found["Tạm tính"] == 435000
    assert found["Giảm giá 10%"] == 43500
    assert found["VAT (8%)"] == 31320
    assert found["Tổng thanh toán"] == 422820
    assert found["Mỗi người"] == 84564


def test_parts_have_their_own_sums():
    plan = cost_sheet.workbook(
        bill(
            [],
            [row("reserve", "Phát sinh", rate=10), row("total", "Tổng cộng")],
            **{
                "Phần âm thanh": [item("Loa", amount=100), item("Micro", amount=50)],
                "Phần trang trí": [item("Hoa", amount=30)],
            },
        )
    )
    found = amounts(plan)
    assert found["Cộng phần âm thanh"] == 150
    assert found["Cộng phần trang trí"] == 30
    assert found["Phát sinh (10%)"] == 18
    assert found["Tổng cộng"] == 198


def test_advance_ends_with_what_is_still_owed():
    plan = cost_sheet.workbook(
        bill(
            [item("Công thợ", amount=800000)],
            [
                row("total", "Tổng chi phí"),
                row("already_paid", "Đã đặt cọc", amount=500000),
            ],
        )
    )
    assert amounts(plan)["Còn phải trả"] == 300000


def test_same_total_is_not_written_twice():
    plan = cost_sheet.workbook(
        bill(
            [item("Loa", amount=100)],
            [row("subtotal", "Tạm tính"), row("total", "Tổng cộng")],
        )
    )
    assert "Tạm tính" not in amounts(plan)
    assert amounts(plan)["Tổng cộng"] == 100


def test_amount_without_a_price_counts_as_one():
    plan = cost_sheet.workbook(
        bill([item("MC", amount=2000000)], [row("total", "Tổng")], priced=True)
    )
    assert amounts(plan)["Tổng"] == 2000000


def test_empty_amounts_count_as_nothing():
    plan = cost_sheet.workbook(
        bill([item("Loa"), item("Hoa")], [row("total", "Tổng")], priced=True)
    )
    assert amounts(plan)["Tổng"] == 0
    assert cells(plan)[1][2] is None


def test_unit_that_says_nothing_has_no_column():
    plan = cost_sheet.workbook(bill([item("Loa", "đơn vị"), item("Hoa")], []))
    assert cells(plan)[0] == ["STT", "Hạng mục", "Số tiền"]


def test_english_sheet_has_english_titles():
    plan = cost_sheet.workbook(
        bill([item("Hosting")], [row("tax", "VAT", rate=7.5)], language="en")
    )
    assert cells(plan)[0] == ["No.", "Item", "Amount"]
    assert list(amounts(plan))[-2:] == ["VAT (7.5%)", "Total"]


def test_figures_nobody_gave_are_left_open():
    request = "Chi phí sinh nhật, trang trí 200.000 đồng, có phí vận chuyển"
    found = cost_sheet.with_given_numbers(
        bill(
            [item("Trang trí", amount=200000), item("Bánh", quantity=3, amount=350000)],
            [
                row("tax", "Thuế VAT (10%)", rate=10),
                row("extra_cost", "Phí vận chuyển", amount=50000),
                row("total", "Tổng"),
            ],
        ),
        {200000},
        request,
        cost_sheet.asked_rates(request),
    )
    first, second = cost_sheet.items_of(found)
    assert first["amount"] == 200000
    assert second["amount"] is None and second["quantity"] is None
    assert [entry["label"] for entry in found["rows"]] == [
        "Phí vận chuyển (chờ điền số tiền)",
        "Tổng",
    ]
    assert found["rows"][0]["amount"] is None


def test_notes_with_figures_nobody_gave_go():
    items = [
        item("Giải thưởng", note="Nhất: 5tr, nhì: 3tr"),
        item("Ăn uống", note="40 người x 250.000"),
        item("Trang trí", note="Hoa, đèn"),
    ]
    found = cost_sheet.with_given_numbers(
        bill(items, []), {40, 250000}, "Họp lớp 40 người, mỗi người 250.000", set()
    )
    assert [entry["note"] for entry in cost_sheet.items_of(found)] == [
        None,
        "40 người x 250.000",
        "Hoa, đèn",
    ]


def test_notes_nobody_asked_for_go():
    """2026-12-28: an unasked note put "trầu" among the drinks of the organisers."""
    request = "Dự toán sửa xe: thay nhớt loại Castrol 120.000, công 80.000"
    items = [
        item("Thay nhớt", note="Loại Castrol"),
        item("Công", note="Cà phê, trầu"),
        item("Lốp"),
    ]
    found = cost_sheet.without_own_notes(bill(items, []), request, request)
    notes = [entry["note"] for entry in cost_sheet.items_of(found)]
    assert notes == ["Loại Castrol", None, None]


def test_notes_the_user_asked_for_stay():
    for request in ("Dự toán 5 khoản, có cột ghi chú", "Make a budget with notes"):
        items = [item("Hoa", note="Hoa tươi, bong bóng")]
        found = cost_sheet.without_own_notes(bill(items, []), request, request)
        assert cost_sheet.items_of(found)[0]["note"] == "Hoa tươi, bong bóng"


def test_rate_nobody_gave_leaves_the_label():
    found = cost_sheet.with_given_numbers(
        bill([item("Lốp")], [row("tax", "Thuế VAT (10%)", rate=10)]),
        set(),
        "Sửa xe, có thuế VAT",
        set(),
    )
    assert found["rows"][0]["label"] == "Thuế VAT (chờ điền số tiền)"


def test_schema_holds_the_number_of_items():
    sections = cost_sheet.list_schema("Dự toán 8 khoản, dự phòng 10%")["properties"][
        "sections"
    ]
    items = sections["items"]["properties"]["items"]
    assert sections["maxItems"] == 1
    assert items["minItems"] == items["maxItems"] == 8
    parted = cost_sheet.list_schema("Dự toán 9 khoản chia hai phần, dự phòng 5%")
    assert parted["properties"]["sections"]["maxItems"] == cost_sheet.MOST_SECTIONS


@pytest.mark.parametrize(
    "request_, language",
    [
        ("Make an Excel quotation with 6 items and the total", "en"),
        ("Lap file Excel du toan 6 mon, VAT 10%, tong cong", "vi"),
        ("Lập file Excel dự toán", "vi"),
    ],
)
def test_language_of_the_sheet(request_, language):
    schema = cost_sheet.list_schema(request_)
    assert schema["properties"]["language"] == {"enum": [language]}


def test_surplus_suggestions_are_cut_but_figures_stay():
    request = "Dự toán 3 khoản chia hai phần"
    parts = {
        "Vật liệu": [item("Cát"), item("Đá"), item("Gạch")],
        "Nhân công": [item("Đào")],
    }
    found = cost_sheet.without_surplus(bill([], [], **parts), request)
    assert [entry["name"] for entry in cost_sheet.items_of(found)] == [
        "Cát",
        "Đá",
        "Đào",
    ]
    parts = {"Vật liệu": [item(str(n), amount=5) for n in range(4)]}
    kept = cost_sheet.without_surplus(bill([], [], **parts), request)
    assert len(cost_sheet.items_of(kept)) == 4


def test_reserve_among_the_items_becomes_another_cost():
    rows = [row("reserve", "Dự phòng (7%)", rate=7), row("total", "Tổng cộng")]
    found = cost_sheet.without_repeated_rows(
        bill([item("Hoa"), item("Chi phí dự phòng", note="10% các khoản")], rows)
    )
    assert cost_sheet.items_of(found)[1]["note"] is None
    assert cost_sheet.items_of(found)[1]["name"] == "Chi phí khác"
    assert not cost_sheet.faults(found, "2 khoản, dự phòng 7%")
    found = cost_sheet.without_repeated_rows(
        bill([item("Chi phí khác"), item("Dự phòng")], rows)
    )
    assert cost_sheet.items_of(found)[1]["name"] == "Khoản bổ sung"


@pytest.mark.parametrize(
    "items, rows, words",
    [
        ([], [], "no items"),
        ([item("Hoa")], [row("reserve", "Dự phòng", rate=10)], "asked for 2"),
        ([item("Khoản 1"), item("Khoản 2")], [row("x", "Dự phòng", 10)], "numbered"),
        ([item("Hoa"), item("Tổng cộng")], [row("x", "Dự phòng", 10)], "Tổng cộng"),
        ([item("Hoa"), item("Loa")], [row("total", "Tổng")], "10%"),
        (
            [item("Hoa"), item("Loa")],
            [row("x", "Dự phòng", 10), row("per_unit", "Mỗi người")],
            "share the total",
        ),
    ],
)
def test_faults_are_named(items, rows, words):
    found = cost_sheet.faults(bill(items, rows), "2 khoản, dự phòng 10%")
    assert any(words in fault for fault in found)


def test_labour_is_not_a_sum():
    found = bill([item("Lốp"), item("Công", amount=80000)], [row("total", "Tổng cộng")])
    assert not cost_sheet.faults(found, "Sửa xe: lốp, công 80.000, tổng cộng")


class Planner:
    """Answers with the given lists, one for each call."""

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    async def plan(self, messages, **_):
        self.asked.append(messages[-1]["content"])
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return json.dumps(answer), {}


def planned(monkeypatch, request, *answers):
    planner = Planner(*answers)
    monkeypatch.setattr(document_tools, "planner", lambda tools: planner)
    now = datetime.datetime(2026, 12, 28, 9, 0, tzinfo=datetime.timezone.utc)
    call = SimpleNamespace(
        identifier="1",
        name="xlsx",
        argument=request,
        owner_text=request,
        messages=[dict(role="user", content="/xlsx " + request)],
        evidence=(),
    )
    tools = SimpleNamespace(clock=lambda: now)
    return asyncio.run(document_tools.cost_plan(tools, call)), planner


@pytest.mark.parametrize("built", [True, False])
def test_only_other_sheets_are_planned_cell_by_cell(monkeypatch, built):
    """A built list never reaches the plan of cells; any other sheet always does."""
    sheet = cost_sheet.workbook(bill([item("Hoa", amount=5)], ROWS))
    asked, made = [], []

    async def cost_plan(tools, call):
        return (sheet, validate_plan("xlsx", sheet)) if built else None

    async def write_plan(tools, owner, call, kind, images, chosen=None):
        asked.append(kind)
        return sheet, validate_plan("xlsx", sheet)

    async def create(kind, decoded, images):
        made.append(decoded)
        return b"file", {}

    monkeypatch.setattr(document_tools, "cost_plan", cost_plan)
    monkeypatch.setattr(document_tools, "write_plan", write_plan)
    now = datetime.datetime(2026, 12, 28, 9, 0, tzinfo=datetime.timezone.utc)
    tools = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace()),
        clock=lambda: now,
        office=SimpleNamespace(create=create),
    )
    call = ToolCall("xlsx", REQUEST, messages=(), owner_text=REQUEST)
    content, plan = asyncio.run(
        document_tools.planned_file(tools, uuid4(), call, "xlsx")
    )
    # The table keeps its rows below the name the host puts on top.
    (drawn,) = [entry["sheets"][0] for entry in made]
    assert content == b"file" and drawn["layout"]["plain"]
    assert len(drawn["rows"]) == len(sheet["sheets"][0]["rows"]) + 2
    assert asked == ([] if built else ["xlsx"])


REQUEST = "Lập file Excel dự toán 2 khoản, dự phòng 10%, tổng cộng"
ROWS = [row("reserve", "Dự phòng", rate=10), row("total", "Tổng cộng")]


def test_cost_plan_builds_the_sheet(monkeypatch):
    answer = bill([item("Hoa"), item("Loa", amount=900000)], ROWS)
    (decoded, plan), planner = planned(monkeypatch, REQUEST, answer)
    assert len(planner.asked) == 1
    assert plan["sheets"][0]["header"] is True
    # 900.000 is not in the request, so it is left for the user to fill in.
    assert amounts(decoded)["Tổng cộng"] == 0


def test_cost_plan_asks_again_with_the_fault(monkeypatch):
    wrong = bill([item("Khoản 1"), item("Khoản 2")], ROWS)
    right = bill([item("Hoa"), item("Loa")], ROWS)
    found, planner = planned(monkeypatch, REQUEST, wrong, right)
    assert found and "only numbered" in planner.asked[1]


@pytest.mark.parametrize(
    "answers",
    [
        [dict(bill([], []), fits=False)],
        [bill([item("Hoa")], ROWS)] * 2,
        [TimeoutError()],
        [[]],
        [{"fits": True}],
    ],
)
def test_other_sheets_and_failures_keep_the_old_path(monkeypatch, answers):
    found, _ = planned(monkeypatch, REQUEST, *answers)
    assert found is None


def test_a_price_is_no_quantity():
    """Thirty cups were bought for 35 people because a cup costs "30 nghìn"."""
    request = "dự toán liên hoan lớp 35 người: trà sữa 30 nghìn một ly, bánh 1,2 triệu"
    counted = cost_sheet.counts(request)
    assert counted == {35}
    listed = bill(
        [item("Trà sữa", quantity=30, price=30000), item("Ly", quantity=35)],
        [row("total", "Tổng")],
    )
    found = cost_sheet.with_given_numbers(listed, {30, 35, 30000}, request, (), counted)
    first, second = cost_sheet.items_of(found)
    assert (first["quantity"], first["price"]) == (None, 30000)
    assert second["quantity"] == 35
    assert cost_sheet.counts("3 cái ghế 250k, giảm 10%, bàn 2tr5") == {3}


def test_a_word_for_money_is_no_unit():
    """ "Công thợ 6 triệu" was one "triệu" at 6.000.000 (2026-12-30)."""
    items = [item("Sơn", "m2", 80, 45000), item("Công thợ", "triệu", 1, 6000000)]
    rows = cells(cost_sheet.workbook(bill(items, [], priced=True)))
    assert "m2" in str(rows) and "triệu" not in str(rows)


def test_a_percentage_of_one_item_is_taken_of_that_item():
    waste = dict(row("extra_cost", "Hao hụt", rate=8), of="Gạch lát sàn")
    made = bill([item("Gạch lát sàn"), item("Công thợ")], [waste, row("total", "Tổng")])
    rows = cost_sheet.workbook(made)["sheets"][0]["rows"]
    line = next(r for r in rows if r[1] == "Hao hụt (8%)")
    formulas = [cell["formula"] for cell in line if type(cell) is dict]
    assert len(formulas) == 1 and re.fullmatch(r"=[A-Z]2\*8%", formulas[0])


def fund(*labels, **names):
    """Income and spending of a class as a list of two parts."""

    def item(name, amount):
        return dict(
            name=name, unit=None, quantity=None, price=None, amount=amount, note=None
        )

    row = dict(rate=None, of=None, amount=None, count=None, kind="total")
    return dict(
        fits=True,
        language="vi",
        title="Quỹ lớp",
        item_title="Khoản",
        priced=False,
        sections=[
            dict(
                name=names.get("first", "Phần thu"),
                items=[item("Hội phí", 6), item("Ủng hộ", 2)],
            ),
            dict(
                name=names.get("second", "Phần chi"),
                items=[item("Quà", 3), item("Photo", 1)],
            ),
        ],
        rows=[dict(row, label=label) for label in labels],
    )


def test_what_is_left_of_a_fund_is_its_income_less_its_spending():
    """Live 2027-01-02: "Còn lại" was the income and the spending added up."""
    rows = cost_sheet.workbook(fund("Còn lại"))["sheets"][0]["rows"]
    assert rows[-1][2]["formula"].lstrip("=") == "C5-C9"
    rows = cost_sheet.workbook(fund("Còn lại", first="Phần chi", second="Phần thu"))
    assert rows["sheets"][0]["rows"][-1][2]["formula"].lstrip("=") == "C9-C5"
    rows = cost_sheet.workbook(fund("Tổng cộng", first="Đợt 1", second="Đợt 2"))
    assert rows["sheets"][0]["rows"][-1][2]["formula"].lstrip("=") == "C5+C9"
    told = cost_sheet.faults(fund("Còn lại", first="Đợt 1", second="Đợt 2"), "quỹ lớp")
    assert any("something taken off" in fault for fault in told)


def test_amounts_the_user_gave_must_stand_with_an_item():
    bill = fund("Tổng cộng")
    for section in bill["sections"]:
        for item in section["items"]:
            item["amount"] = None
    for request, open_ in (
        ("thuê sân 5 triệu, đồ ăn 12 triệu", True),
        ("điện 500k, nước 200k", True),
        ("tiệc năm 2027 cho 1200 người", False),
        ("tiệc năm 2027, ngân sách 50.000.000", False),
        ("ngân sách từ 20 triệu đến 25 triệu", False),
        ("MST 0312345678, điện thoại 0912345678", False),
    ):
        assert cost_sheet.unpriced(bill, request) is open_, request


def test_income_and_spending_have_two_named_parts():
    sections = cost_sheet.list_schema("Excel thu chi quỹ lớp")["properties"]["sections"]
    assert sections["maxItems"] == 2
    assert "Phần chi" in sections["items"]["properties"]["name"]["enum"]
    assert (
        cost_sheet.list_schema("chi phí tiệc")["properties"]["sections"]["maxItems"]
        == 1
    )
    for label in ("Tổng cộng", "Tồn cuối"):
        rows = cost_sheet.workbook(fund(label))["sheets"][0]["rows"]
        assert rows[-1][2]["formula"].lstrip("=") == "C5-C9"


def test_a_weekday_or_details_are_no_fund():
    for request, fund_of in (
        ("6 khoản chi phí cho tiệc sinh nhật thứ Bảy", False),
        ("báo giá chi tiết 8 hạng mục, thứ Hai", False),
        ("Excel thu chi quỹ lớp", True),
        ("excel thu chi quy lop", True),
    ):
        assert cost_sheet.of_a_fund(request) is fund_of


def test_a_reserve_of_a_fund_lessens_what_is_left():
    bill = fund("Còn lại")
    bill["rows"] = [
        dict(
            kind="reserve", label="Dự phòng", rate=10, amount=None, of=None, count=None
        ),
        *bill["rows"],
    ]
    rows = cost_sheet.workbook(bill)["sheets"][0]["rows"]
    assert rows[-2][2]["formula"] == "=C9*10%"
    assert rows[-1][2]["formula"] == "=C5-C9-C10"
