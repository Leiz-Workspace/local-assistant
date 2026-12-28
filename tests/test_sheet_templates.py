"""Excel templates: the library, what a user's facts may become, the workbook and the choice."""

import asyncio
import json
import re
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from apps.harness import document_tools, sheet_files
from src.application.services import editions, sheet_templates
from src.application.services.office_plan_contract import OfficePlanError, validate_plan
from src.application.services.vietnamese_money import amounts
from src.infrastructure import office_output_checks
from src.infrastructure.office_create_worker import build_xlsx, verify_xlsx

TODAY = date(2026, 12, 28)
LIBRARY = sheet_templates.library()


def built(template, values):
    """The checked plan and the openpyxl workbook of a template."""
    from io import BytesIO

    from openpyxl import load_workbook

    plan = validate_plan("xlsx", sheet_templates.workbook(template, values))
    data, formulas, charts = build_xlsx(plan)
    data = office_output_checks.normalize_targets(data)
    verify_xlsx(data, plan, formulas, charts)
    return plan, load_workbook(BytesIO(data))


def cleaned(key, raw, source):
    """The values the host keeps of an answer to a template."""
    given = document_tools.given_numbers(source) | sheet_files.cost_sheet.numbers(
        source
    )
    whole = {"title": "Bảng", "unit": "", "period": "", **raw}
    return sheet_templates.clean_values(LIBRARY[key], whole, source, given, TODAY)[0]


def column(sheet, title):
    """The letter and the last header row of the column with this title."""
    for row in sheet.iter_rows():
        for cell in row:
            if cell.value == title:
                return cell.column_letter, cell.row
    raise AssertionError(title)


def test_the_library_covers_the_groups_of_office_work():
    groups = {}
    for item in LIBRARY.values():
        groups.setdefault(item["group"], []).append(item["id"])
    assert len(LIBRARY) >= 150 and len(groups) >= 16
    assert min(map(len, groups.values())) >= 5


@pytest.mark.parametrize("key", LIBRARY)
def test_each_template_makes_a_workbook_the_checks_accept(key):
    plan, _ = built(LIBRARY[key], {})
    for sheet in plan["sheets"]:
        assert sheet["layout"]["table"][0] <= sheet["layout"]["table"][1]


def test_each_template_says_which_edition_has_it():
    office = editions.allowed(LIBRARY, "hanh_chinh")
    assert 0 < len(office) < len(LIBRARY)
    assert all("hanh_chinh" in item["editions"] for item in office.values())


@pytest.mark.parametrize(
    "change",
    [
        {"surprise": 1},
        {"id": ""},
        {"sheets": []},
    ],
)
def test_a_broken_template_is_refused(change):
    with pytest.raises(sheet_templates.SheetTemplateError):
        sheet_templates.check_template({**LIBRARY["hoa-von"], **change}, "x.json")


def test_a_formula_with_an_unknown_name_is_refused():
    template = json.loads(json.dumps(LIBRARY["chia-tien-nhom"]))
    template["sheets"][0]["columns"][3]["formula"] = "{khong_co}+1"
    with pytest.raises(sheet_templates.SheetTemplateError):
        sheet_templates.workbook(template, {})


def test_facts_nobody_gave_are_left_out():
    source = "bảng lương: chị Hoa 7 triệu làm 26 công, anh Tùng 6,5 triệu"
    rows = [
        dict(ten="Chị Hoa", lcb=7000000, cong=26),
        dict(ten="Anh Tùng", lcb=6500000, cong=22),
        dict(ten="Nguyễn Văn A", lcb=9000000, cong=26),
    ]
    template = LIBRARY["bang-luong-don-gian"]
    keys = [c["key"] for c in sheet_templates.asked_columns(template["sheets"][0])]
    rows = [{key: row.get(key) for key in keys} for row in rows]
    sheet = template["sheets"][0]["id"]
    kept = cleaned("bang-luong-don-gian", {"sheets": {sheet: {"rows": rows}}}, source)
    kept = kept["sheets"][sheet]["rows"]
    money = next(k for k in keys if kept[0].get(k) == 7000000)
    assert [row[money] for row in kept] == [7000000, 6500000, None]
    assert [row["ten"] for row in kept] == ["Chị Hoa", "Anh Tùng", None]


def holder(source):
    """The rules for one user's words."""
    given = document_tools.given_numbers(source) | sheet_files.cost_sheet.numbers(
        source
    )
    return sheet_templates.Cleaner(source, {float(n) for n in given}, TODAY)


@pytest.mark.parametrize(
    "source,field,value,kept",
    [
        ("vay 500 triệu trong 5 năm", {"kind": "int"}, 60, 60),
        ("vay 500 triệu trong 5 năm", {"kind": "int"}, 48, None),
        ("chi phí 40 triệu/tháng", {"kind": "money"}, 40000000, 40000000),
        ("lãi 9%/năm", {"kind": "rate", "yearly": True}, 9, 0.09),
        ("lãi 1,5% mỗi tháng", {"kind": "rate", "yearly": True}, 1.5, 0.18),
        ("lãi 1,5% mỗi tháng", {"kind": "rate", "yearly": True}, 18, 0.18),
        ("lai 0,4%/thang", {"kind": "rate", "yearly": True}, 0.4, 0.048),
        ("lãi 9%/năm", {"kind": "rate", "yearly": True}, 7, None),
        ("làm 3 năm", {"kind": "number", "months": 12}, 3, 12),
        ("vay trong 5 năm", {"kind": "int", "months": 600}, 5, 60),
        ("vay trong 5 năm", {"kind": "int", "months": 600}, 60, 60),
        ("làm 8 tháng", {"kind": "number", "months": 12}, 8, 8),
        ("làm 3 năm 3 tháng", {"kind": "number", "months": 12}, 3, 3),
        ("tháng 12/2026", {"kind": "period"}, "Tháng 12 năm 2026", "Tháng 12 năm 2026"),
        (
            "lương tháng 12",
            {"kind": "period"},
            "Tháng 12 năm 2026",
            "Tháng 12 năm 2026",
        ),
        ("bảng lương", {"kind": "period"}, "Tháng 12 năm 2026", None),
        ("học kỳ 1 lớp 8A", {"kind": "period"}, "Học kỳ 1", "Học kỳ 1"),
        ("12 hộ dân đóng quỹ", {"kind": "period"}, "Tháng 12 năm 2026", None),
        ("quý I/2027", {"kind": "period"}, "Quý 1 năm 2027", "Quý 1 năm 2027"),
        ("báo cáo năm 2025", {"kind": "period"}, "Năm 2025", "Năm 2025"),
        ("báo cáo", {"kind": "period"}, "Năm 2026", None),
        ("đã trả 3 triệu", {"kind": "money"}, 0, None),
        ("đi 3 ngày 2 đêm", {"write": True}, "Khách sạn (3 đêm)", "Khách sạn"),
        ("đi 3 ngày 2 đêm", {"write": True}, "Khách sạn 2 đêm", "Khách sạn 2 đêm"),
        ("đi Đà Lạt", {"write": True}, "Đi từ TP.HCM đến Đà Lạt", "Đi đến Đà Lạt"),
        (
            "từ Huế đi Đà Lạt",
            {"write": True},
            "Đi từ Huế đến Đà Lạt",
            "Đi từ Huế đến Đà Lạt",
        ),
        ("đi Đà Lạt", {"write": True}, "N/A", None),
        ("anh Phúc nợ", {}, "Anh Phúc", "Anh Phúc"),
        ("anh Phúc nợ", {}, "Anh Nam", None),
        ("12 hộ dân tổ 5", {}, "Hộ 5", None),
        ("phòng 101, 102", {}, "Phòng 102", "Phòng 102"),
    ],
)
def test_what_may_stand_in_a_cell(source, field, value, kept):
    assert holder(source).held(field, value) == kept


@pytest.mark.parametrize(
    "value,offset",
    [
        ("15/01/2027", 0),
        ("2027-01-15", 0),
        ("15-1-2027", 0),
        ("17/01/2027", 2),
        ("25/01/2027", None),
        ("2027-01-25", None),
    ],
)
def test_the_days_after_a_given_day(value, offset):
    first = (date(2027, 1, 15) - date(1899, 12, 30)).days
    got = holder("đi Đà Lạt 3 ngày từ 15/1/2027").held({"kind": "date"}, value)
    assert got == (None if offset is None else first + offset)


@pytest.mark.parametrize(
    "source,days",
    [
        ("kế hoạch tuần từ 4/1/2027", 7),
        ("lịch tuần 4/1", 7),
        ("họp ngày 4/1/2027", 0),
        ("đi 3 ngày từ 4/1", 3),
    ],
)
def test_how_far_the_days_of_the_user_reach(source, days):
    assert sheet_templates.spans(source) == days


@pytest.mark.parametrize(
    "days,last,kept",
    [(None, "15/01/2027", 11), (None, "2027-01-04", None), (7, "15/01/2027", 7)],
)
def test_the_last_day_gives_the_number_of_days(days, last, kept):
    sheet = LIBRARY["tien-do-du-an"]["sheets"][0]
    row = {column["key"]: None for column in sheet_templates.answer_columns(sheet)}
    name = sheet_templates.name_column(sheet)["key"]
    row |= {name: "Thiết kế", "bd": "05/01/2027", "so": days, "so_den": last}
    source = "thiết kế 7 ngày, từ 5/1/2027 đến 15/1/2027, họp 4/1/2027"
    part = {"rows": [row]}
    if inputs := sheet_templates.asked_inputs(sheet):
        part["inputs"] = {item["key"]: None for item in inputs}
    got = cleaned("tien-do-du-an", {"sheets": {sheet["id"]: part}}, source)
    (row,) = got["sheets"][sheet["id"]]["rows"]
    assert row["so"] == kept and "so_den" not in row


def test_used_electricity_is_charged_without_an_old_reading():
    sheet = LIBRARY["tien-phong-tro"]["sheets"][0]
    charges = {
        c["key"]: c["when"] for c in sheet["columns"] if c["key"] in ("td", "tn")
    }
    assert charges == {"td": ["d2", "$gd"], "tn": ["n2", "$gn"]}


@pytest.mark.parametrize(
    "source,title,kept",
    [
        (
            "trả góp điện thoại",
            "Trả góp điện thoại tháng 12 năm 2026",
            "Trả góp điện thoại",
        ),
        ("báo cáo năm 2026", "Báo cáo năm 2026", "Báo cáo năm 2026"),
        ("chi tiêu tuần này", "Chi tiêu tuần 28/12/2026", "Chi tiêu"),
        ("họp 5/1/2027", "Họp ngày 5/1/2027", "Họp ngày 5/1/2027"),
        ("lương tháng 1", "Bảng lương tháng 1/2027", "Bảng lương tháng 1/2027"),
    ],
)
def test_a_file_name_has_no_month_of_its_own(source, title, kept):
    assert holder(source).without_own_time(title) == kept


@pytest.mark.parametrize(
    "source,first,last",
    [("áo xong trước 20/1/2027", None, 46407), ("áo bắt đầu 20/1/2027", 46407, None)],
)
def test_a_day_said_once_fills_one_column(source, first, last):
    columns = [
        {"key": "lenh", "kind": "short", "width": 14},
        {"key": "sp", "width": 28},
        {"key": "bd", "kind": "date"},
        {"key": "han", "kind": "date"},
    ]
    row = dict(lenh="Áo", sp="Áo", bd=46407, han=46407)
    holder(source).without_repeats(row, columns)
    assert row == dict(lenh=None, sp="Áo", bd=first, han=last)


def test_a_row_must_be_named_and_sorted():
    rows = sheet_templates.schema(LIBRARY["chi-tieu-ca-nhan"])["properties"]["sheets"]
    rows = rows["properties"]["ct"]["properties"]["rows"]["items"]["properties"]
    assert rows["nd"] == {"type": "string", "maxLength": sheet_templates.TEXT_CHARS}
    posts = sheet_templates.schema(LIBRARY["viec-can-lam"])["properties"]["sheets"]
    (posts,) = posts["properties"].values()
    assert None in posts["properties"]["rows"]["items"]["properties"]["uu"]["enum"]
    assert None not in rows["nhom"]["enum"] and None in rows["ht"]["enum"]


def test_a_day_stays_with_what_happened_then():
    paid = [
        dict(ten=name, da=200000, ngay="20/11/2026", ghi=None)
        for name in ("An", "Bình")
    ]
    keys = [
        [c["key"] for c in sheet_templates.asked_columns(sheet)]
        for sheet in LIBRARY["quy-lop"]["sheets"]
    ]
    spent = [dict(ngay="20/11/2026", nd="Mua hoa", tien=150000)]
    rows = [
        [{key: row.get(key) for key in names} for row in part]
        for names, part in zip(keys, (paid, spent))
    ]
    sheets = {"thu": {"rows": rows[0]}, "chi": {"rows": rows[1]}}
    source = (
        "quỹ 200 nghìn, An đóng đủ, Bình đóng đủ; đã chi mua hoa 20/11 hết 150 nghìn"
    )
    values = cleaned("quy-lop", {"sheets": sheets}, source)["sheets"]
    day = next(key for key in keys[0] if key.startswith("ngay") or key == "ngay")
    assert [row[day] for row in values["thu"]["rows"]] == [None, None]
    assert values["chi"]["rows"][0]["ngay"] is not None


def test_what_was_spent_is_no_budget():
    spent = [
        dict(ngay=None, nd="Đi chợ", nhom="Ăn uống", tien=350000, ht=None, ghi=None)
    ]
    groups = [dict(row="n1", ns=350000), dict(row="n2", ns=2000000)]
    for group in groups:
        group["ghi"] = None
    sheets = {"ct": {"rows": spent}, "th": {"rows": groups}}
    source = "đi chợ 350 nghìn, nhà ở dự định chi 2 triệu"
    values = cleaned("chi-tieu-ca-nhan", {"sheets": sheets}, source)["sheets"]
    assert values["ct"]["rows"][0]["tien"] == 350000
    assert [row["ns"] for row in values["th"]["rows"]][-1] == 2000000
    assert all(row["ns"] != 350000 for row in values["th"]["rows"])


def test_an_amount_in_whole_dong_has_that_unit():
    columns = [{"key": "dv"}, {"key": "so", "kind": "number"}]
    row = {"dv": "Triệu đồng", "so": 500000000}
    holder("").with_plain_unit(row, columns)
    assert row["dv"] == "đồng"
    row = {"dv": "Triệu đồng", "so": 500}
    holder("").with_plain_unit(row, columns)
    assert row["dv"] == "Triệu đồng"


def test_goods_received_meet_the_goods_in_stock():
    empty = dict(ma=None, dvt=None, dau=None, gia=None, min=None)
    stock = [{**empty, "ten": "Gạo", "dau": 50}, {**empty, "ten": "Nước mắm"}]
    moves = [
        dict(ngay=None, so=None, ten=name, sl=count, doi=None, ghi=None)
        for name, count in (("Gạo ST25", 100), ("Nước mắm", 50))
    ]
    sheets = {"ton": {"rows": stock}, "nhap": {"rows": moves}}
    source = "nhập xuất tồn: gạo ST25 tồn 50, nhập 100; nước mắm nhập 50"
    values = cleaned("nhap-xuat-ton", {"sheets": sheets}, source)
    assert [r["ten"] for r in values["sheets"]["nhap"]["rows"]] == ["Gạo", "Nước mắm"]
    _, book = built(LIBRARY["nhap-xuat-ton"], values)
    letter, header = column(book.worksheets[0], "Nhập")
    name, _ = column(book.worksheets[0], "Tên hàng")
    assert f"{name}{header + 1}" in book.worksheets[0][f"{letter}{header + 1}"].value


def test_a_suggested_total_row_is_dropped():
    template = LIBRARY["ke-hoach-du-lich"]
    keys = [c["key"] for c in sheet_templates.asked_columns(template["sheets"][1])]
    rows = [{k: None for k in keys} | {"ten": t} for t in ("Khách sạn", "Tổng chi phí")]
    raw = {"sheets": {"cp": {"rows": rows}}}
    kept = cleaned("ke-hoach-du-lich", raw, "đi Đà Lạt")["sheets"]["cp"]["rows"]
    assert [row["ten"] for row in kept] == ["Khách sạn"]


def test_the_table_has_as_many_rows_as_the_user_needs():
    values = {"sheets": {"dd": {"inputs": {}, "rows": [], "size": 45}}}
    plan, _ = built(LIBRARY["diem-danh"], values)
    first, last = plan["sheets"][0]["layout"]["table"]
    head = plan["sheets"][0]["layout"]["header"]
    assert last - head[1] >= 45 and first == head[0]


def test_formulas_read_the_cells_of_their_row():
    rows = [{"ten": "Lan", "da": 1200000}, {"ten": "Nam", "da": 300000}]
    _, book = built(LIBRARY["chia-tien-nhom"], {"sheets": {"ct": {"rows": rows}}})
    sheet = book.worksheets[0]
    letter, header = column(sheet, "Phần phải chịu")
    paid, _ = column(sheet, "Đã trả trước")
    formula = sheet[f"{letter}{header + 1}"].value
    assert formula.startswith("=IF(") and "COUNTA(" in formula
    assert re.search(rf"\${paid}\$\d+", formula)


def test_a_long_signature_title_wraps_in_a_narrow_place():
    decoded = sheet_templates.workbook(LIBRARY["hkd-doanh-thu-s1a"], {})
    (sheet,) = decoded["sheets"]
    signs = {
        cell["value"]: (number, bool(cell.get("wrap")))
        for number, row in enumerate(sheet["rows"], 1)
        for cell in row
        if cell.get("value") in ("Người lập biểu", "Người đại diện hộ kinh doanh")
    }
    number, wrapped = signs["Người đại diện hộ kinh doanh"]
    assert wrapped and not signs["Người lập biểu"][1]
    assert dict(sheet["layout"]["heights"])[number] > 30


def test_an_edited_choice_and_a_mark_reach_the_file():
    _, book = built(LIBRARY["viec-can-lam"], {})
    sheet = book.worksheets[0]
    lists = [rule.formula1 for rule in sheet.data_validations.dataValidation]
    assert any("Hoàn thành" in formula for formula in lists)
    assert len(sheet.conditional_formatting) >= 2
    assert sheet.print_title_rows


@pytest.mark.parametrize(
    "layout",
    [
        {"header": [1, 1]},
        {"header": [1, 1], "table": [1, 999]},
        {"header": [1, 1], "table": [1, 2], "other": 1},
        {"header": [1, 1], "table": [1, 2], "merges": ["A1:ZZZ9"]},
    ],
)
def test_a_wrong_layout_is_refused(layout):
    sheet = {"name": "A", "rows": [["a", "b"], ["c", "d"]], "layout": layout}
    with pytest.raises(OfficePlanError):
        validate_plan("xlsx", {"title": "T", "sheets": [sheet]})


@pytest.mark.parametrize(
    "text,found",
    [
        ("40 triệu/tháng", {40000000}),
        ("65.000/kg", {65000}),
        ("25k/ly", {25000}),
        ("số 1234/QĐ-UBND", set()),
        ("ngày 5/1/2027", set()),
    ],
)
def test_a_price_for_a_unit_is_an_amount(text, found):
    assert amounts(text) == found


def test_a_decimal_before_a_full_stop_is_read():
    assert sheet_files.cost_sheet.numbers("cuối kỳ 9,5. Làm Excel") == {9.5}
    assert sheet_files.cost_sheet.numbers("giá 1.250.000 đồng") == set()


class Answers:
    """CORE with one prepared answer for each question."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    async def plan(self, messages, schema=None, **_):
        self.calls.append((messages, schema))
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return json.dumps(answer), None


def ask(monkeypatch, request, *answers):
    """What the templates make of one request."""
    core = Answers(*answers)
    monkeypatch.setattr(document_tools, "planner", lambda tools: core)
    now = datetime(2026, 12, 28, 9, tzinfo=timezone.utc)
    call = SimpleNamespace(
        identifier="1",
        name="xlsx",
        argument=request,
        owner_text=request,
        messages=[dict(role="user", content="/xlsx " + request)],
        evidence=(),
        sources=None,
        given=(),
        read=False,
        attachments=(),
    )
    tools = SimpleNamespace(clock=lambda: now, app=None)
    return asyncio.run(sheet_files.templated_sheet(tools, call)), core


LOAN = "Vay 500 triệu trong 5 năm lãi 9%/năm trả đều hằng tháng, làm Excel"


def loan(**inputs):
    """An answer for the loan template."""
    sheet = LIBRARY["vay-tra-deu"]["sheets"][0]["id"]
    whole = {"so": 500000000, "r": 9, "n": 60, **inputs}
    return dict(
        title="Lịch trả góp", unit="", period="", sheets={sheet: {"inputs": whole}}
    )


def test_a_request_becomes_a_templated_workbook(monkeypatch):
    template, enough = {"template": "vay-tra-deu"}, {"missing": []}
    (decoded, plan), core = ask(monkeypatch, LOAN, template, enough, loan())
    assert len(core.calls) == 3
    cells = [cell["value"] for row in plan["sheets"][0]["rows"] for cell in row]
    assert {500000000, 0.09, 60} <= {c for c in cells if not isinstance(c, str)}
    assert "Lịch trả góp đều" in plan["review"][0]
    assert decoded["title"] == "Lịch trả góp"


def test_an_amount_left_out_is_asked_for_once_more_and_then_told(monkeypatch):
    template, enough = {"template": "vay-tra-deu"}, {"missing": []}
    answers = template, enough, loan(so=None), loan()
    (_, plan), core = ask(monkeypatch, LOAN, *answers)
    assert "500.000.000" in core.calls[3][0][-1]["content"]
    assert not any("CẢNH BÁO" in line for line in plan["review"])
    answers = template, enough, loan(so=None), loan(so=None)
    (_, plan), _ = ask(monkeypatch, LOAN, *answers)
    assert any("500.000.000" in line for line in plan["review"])


@pytest.mark.parametrize("key", [sheet_files.COST, sheet_files.OTHER])
def test_another_sheet_is_planned_as_before(monkeypatch, key):
    got, core = ask(monkeypatch, "Excel bảng cửu chương", {"template": key})
    assert got is None and len(core.calls) == 1


def test_an_english_request_gets_no_vietnamese_template(monkeypatch):
    got, core = ask(monkeypatch, "Make an Excel payroll for the 5 people of my team")
    assert got is None and not core.calls


def test_a_template_without_what_the_user_asks_is_not_used(monkeypatch):
    request = "Excel kế hoạch du lịch 3 ngày, dự phòng 10%"
    answers = {"template": "ke-hoach-du-lich"}, {"missing": ["dự phòng 10%"]}
    got, core = ask(monkeypatch, request, *answers)
    assert got is None and len(core.calls) == 2


def test_a_template_that_loses_several_amounts_is_not_used(monkeypatch):
    template, enough = {"template": "vay-tra-deu"}, {"missing": []}
    request = LOAN + ", phí hồ sơ 2 triệu, bảo hiểm 3 triệu"
    got, core = ask(monkeypatch, request, template, enough, loan(), loan())
    assert got is None and len(core.calls) == 4


def test_a_missing_part_core_made_up_does_not_count(monkeypatch):
    template, invented = {"template": "vay-tra-deu"}, {"missing": ["phí trả trước hạn"]}
    got, _ = ask(monkeypatch, LOAN, template, invented, loan())
    assert got


@pytest.mark.parametrize("failure", [TimeoutError(), ValueError("x"), {"other": 1}])
def test_a_failure_leaves_the_request_to_the_old_way(monkeypatch, failure):
    assert ask(monkeypatch, LOAN, failure)[0] is None


def test_a_cancelled_request_stays_cancelled(monkeypatch):
    with pytest.raises(asyncio.CancelledError):
        ask(monkeypatch, LOAN, asyncio.CancelledError())
