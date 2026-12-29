"""Excel templates: the library, what a user's facts may become, the workbook and the choice."""

import asyncio
import io
import json
import re
import zipfile
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from apps.harness import document_tools, sheet_files
from src.application.services import editions, sheet_charts, sheet_templates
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
    template = LIBRARY["bang-luong"]
    keys = [c["key"] for c in sheet_templates.asked_columns(template["sheets"][0])]
    rows = [{key: row.get(key) for key in keys} for row in rows]
    sheet = template["sheets"][0]["id"]
    kept = cleaned("bang-luong", {"sheets": {sheet: {"rows": rows}}}, source)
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
    """Only the new reading and the price are waited for."""
    sheet = LIBRARY["tien-phong-tro"]["sheets"][0]
    columns = {c["key"]: c for c in sheet["columns"]}
    assert columns["td"]["when"] == ["d2", "$gd"]
    # Water is a fixed sum for a room, for a person, or read from the meter.
    water = columns["tn"]["formula"]
    assert water.index("$gk") < water.index("$gp") < water.index('OR({n2}="",{$gn}="")')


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


FINE = {"facts": []}


class Answers:
    """CORE with one prepared answer for each question."""

    def __init__(self, *answers):
        self.answers, self.calls, self.checks = list(answers), [], []

    async def plan(self, messages, schema=None, **_):
        self.calls.append((messages, schema))
        if "same" in (schema or {}).get("properties", ()):
            return json.dumps(
                {"same": "Số tháng vay" not in messages[0]["content"]}
            ), None
        if "facts" in (schema or {}).get("properties", ()):
            return json.dumps(self.checks.pop(0) if self.checks else FINE), None
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return json.dumps(answer), None


def ask(monkeypatch, request, *answers, checks=()):
    """What the templates make of one request."""
    core = Answers(*answers)
    core.checks = list(checks)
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
    template, enough = {"template": "vay-tra-deu"}, {"missing": [], "question": False}
    (decoded, plan), core = ask(monkeypatch, LOAN, template, enough, loan())
    assert len(core.calls) == 4
    cells = [cell["value"] for row in plan["sheets"][0]["rows"] for cell in row]
    assert {500000000, 0.09, 60} <= {c for c in cells if not isinstance(c, str)}
    assert "Lịch trả góp đều" in plan["review"][0]
    assert decoded["title"] == "Lịch trả góp"


def test_an_amount_left_out_is_asked_for_once_more_and_then_told(monkeypatch):
    template, enough = {"template": "vay-tra-deu"}, {"missing": [], "question": False}
    answers = template, enough, loan(so=None), loan()
    (_, plan), core = ask(monkeypatch, LOAN, *answers)
    assert "500.000.000" in core.calls[4][0][-1]["content"]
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
    answers = (
        {"template": "ke-hoach-du-lich"},
        {"missing": ["dự phòng 10%"], "question": False},
        {"template": sheet_files.OTHER},
    )
    got, core = ask(monkeypatch, request, *answers)
    assert got is None and len(core.calls) == 3


def test_what_one_template_lacks_the_next_one_may_have(monkeypatch):
    """Measured 2026-12-29: sales by seller and by goods ended without any template."""
    lacking = {"missing": ["trả đều hằng tháng"], "question": False}
    enough = {"missing": [], "question": False}
    answers = {"template": "so-cho-vay"}, lacking, {"template": "vay-tra-deu"}, enough
    (_, plan), core = ask(monkeypatch, LOAN, *answers, loan())
    assert "Lịch trả góp đều" in plan["review"][0]
    offered = core.calls[2][1]["properties"]["template"]["enum"]
    assert "so-cho-vay" not in offered and "vay-tra-deu" in offered
    got, core = ask(monkeypatch, LOAN, *answers[:3], lacking)
    assert got is None and len(core.calls) == 4


def test_a_template_that_loses_several_amounts_is_not_used(monkeypatch):
    template, enough = {"template": "vay-tra-deu"}, {"missing": [], "question": False}
    request = LOAN + ", phí hồ sơ 2 triệu, bảo hiểm 3 triệu"
    got, core = ask(monkeypatch, request, template, enough, loan(), loan())
    assert got is None and len(core.calls) == 7


def test_a_missing_part_core_made_up_does_not_count(monkeypatch):
    template, invented = (
        {"template": "vay-tra-deu"},
        {"missing": ["phí trả trước hạn"], "question": False},
    )
    got, _ = ask(monkeypatch, LOAN, template, invented, loan())
    assert got


@pytest.mark.parametrize("failure", [TimeoutError(), ValueError("x"), {"other": 1}])
def test_a_failure_leaves_the_request_to_the_old_way(monkeypatch, failure):
    assert ask(monkeypatch, LOAN, failure)[0] is None


def test_a_cancelled_request_stays_cancelled(monkeypatch):
    with pytest.raises(asyncio.CancelledError):
        ask(monkeypatch, LOAN, asyncio.CancelledError())


ROOMS = (
    "Tạo Excel quản lý 5 phòng trọ tháng 12, giá phòng 2,5 triệu, điện 3.800 đồng/số, "
    "nước 100 nghìn mỗi phòng"
)


def rooms(request, **inputs):
    """The values of the rooms to let when CORE answers with ``inputs``."""
    template = LIBRARY["tien-phong-tro"]
    sheet = template["sheets"][0]
    row = {c["key"]: None for c in sheet_templates.answer_columns(sheet)}
    given = {"gd": None, "gn": None, "gk": None, "gp": None, **inputs}
    part = dict(inputs=given, rows=[{**row, "tp": 2500000}] * 5, size=5)
    raw = dict(title="Phòng trọ", unit="", period="", sheets={sheet["id"]: part})
    numbers = {5, 12, 2500000, 3800, 100000, 50000}
    values, _ = sheet_templates.clean_values(
        template, raw, request, numbers, date(2026, 12, 28)
    )
    return values, values["sheets"][sheet["id"]]


def test_a_price_for_another_unit_goes_where_that_unit_is_asked():
    """Live 2026-12-28 100 000 a room became the price of one m³ and no room paid for water."""
    values, part = rooms(ROOMS, gd=3800, gn=100000)
    assert part["inputs"] == {"gd": 3800, "gn": None, "gk": 100000, "gp": None}
    assert values["left"] == []
    _, part = rooms(ROOMS.replace("mỗi phòng", "một khối"), gn=100000)
    assert part["inputs"]["gn"] == 100000


def test_a_price_no_place_is_made_for_is_told():
    request = ROOMS.replace("mỗi phòng", "mỗi máy giặt")
    values, part = rooms(request, gn=100000)
    assert part["inputs"]["gn"] is None
    assert values["left"] == ["nước 100 nghìn mỗi máy giặt"]
    decoded = sheet_templates.workbook(LIBRARY["tien-phong-tro"], values)
    cells = [c.get("value") for row in decoded["sheets"][0]["rows"] for c in row]
    assert "Thông tin khác: nước 100 nghìn mỗi máy giặt." in cells


def test_rooms_nobody_named_are_numbered():
    _, part = rooms(ROOMS)
    assert [row["phong"] for row in part["rows"]] == [f"Phòng {n}" for n in range(1, 6)]


def test_what_has_no_place_is_kept_in_the_users_words():
    """What CORE adds of its own is no word of the user."""
    kept = sheet_templates.without_place(
        ["phí hồ sơ 2 triệu"],
        ["Phí hồ sơ", "bảo hiểm 5 triệu"],
        "vay, phí hồ sơ 2 triệu",
    )
    assert kept == ["phí hồ sơ 2 triệu"]


@pytest.mark.parametrize(
    "request_,first,lost",
    [
        ("vay 5 năm, bắt đầu từ 01/01/2027", None, ["bắt đầu từ 01/01/2027"]),
        ("vay 5 năm, bắt đầu từ 01/01/2027", 46388, []),
        ("vay từ ngày 5 tháng 1", None, ["vay từ ngày 5 tháng 1"]),
        ("trả trước 1/3, vay 5 năm", None, []),
    ],
)
def test_a_day_without_a_cell_is_found(request_, first, lost):
    template = LIBRARY["vay-tra-deu"]
    part = dict(inputs={"ngay": first}, rows=[], size=None)
    values = dict(title="Vay", period="", left=[], sheets={"v": part})
    assert sheet_templates.lost_days(template, values, request_) == lost


def test_a_day_left_out_is_asked_for_once_more(monkeypatch):
    template, enough = {"template": "vay-tra-deu"}, {"missing": [], "question": False}
    request = LOAN + ", bắt đầu từ 01/01/2027"
    answers = template, enough, loan(ngay=None), loan(ngay="01/01/2027")
    (_, plan), core = ask(monkeypatch, request, *answers)
    assert "01/01/2027" in core.calls[4][0][-1]["content"]
    assert "Ngày bắt đầu vay: 01/01/2027" in plan["told"]["text"]


def test_the_host_describes_the_workbook(monkeypatch):
    """Live 2026-12-28 the model told of columns the loan table did not have."""
    template, enough = {"template": "vay-tra-deu"}, {"missing": [], "question": False}
    (_, plan), _ = ask(monkeypatch, LOAN, template, enough, loan())
    told = plan["told"]["text"]
    assert "giá mua: 500.000.000 đồng; Lãi suất một năm: 9%; Số tháng vay: 60" in told
    assert "Còn trống, bạn điền khi có: Ngày bắt đầu vay" in told
    asked = {"missing": [], "question": True}
    # No answer to the question comes: the file is still described.
    (_, plan), _ = ask(monkeypatch, LOAN, template, asked, loan(), {"answer": ""})
    assert plan["told"]["text"].startswith("- Đã ghi vào bảng")


def fact(words, stands, label=""):
    """One line of the comparison with the user's words."""
    return dict(words=words, label=label, stands=stands)


def test_a_fact_the_comparison_misses_is_filled_in_again_and_then_told(monkeypatch):
    """Measured 2026-12-28: six months without repaying were left out in silence."""
    template, enough = {"template": "vay-tra-deu"}, {"missing": [], "question": False}
    request = LOAN + ", ân hạn gốc sáu tháng đầu"
    gap = {"facts": [fact("ân hạn gốc sáu tháng đầu", "none")]}
    answers = template, enough, loan(), loan()
    (_, plan), core = ask(monkeypatch, request, *answers, checks=[gap, gap])
    assert "ân hạn gốc sáu tháng đầu" in core.calls[4][0][-1]["content"]
    assert (
        "Mẫu không có ô riêng cho:** “ân hạn gốc sáu tháng đầu”" in plan["told"]["text"]
    )


def test_what_the_comparison_calls_missing_must_be_missing(monkeypatch):
    """The words are the user's, and the figure is nowhere in the table."""
    template, enough = {"template": "vay-tra-deu"}, {"missing": [], "question": False}
    found = [fact("Vay 500 triệu", "none"), fact("phí 9 triệu", "none")]
    found += [fact("5 năm", "wrong"), fact("làm Excel", "none")]
    answers = template, enough, loan()
    (_, plan), core = ask(monkeypatch, LOAN, *answers, checks=[{"facts": found}])
    assert len(core.calls) == 4 and "không có ô" not in plan["told"]["text"]


def test_a_fact_in_the_wrong_place_is_told(monkeypatch):
    template, enough = {"template": "vay-tra-deu"}, {"missing": [], "question": False}
    odd = {"facts": [fact("lãi 9%/năm", "wrong", "Số tháng vay")]}
    answers = template, enough, loan(), loan()
    (_, plan), _ = ask(monkeypatch, LOAN, *answers, checks=[odd, odd])
    assert "nằm sai ô:** “lãi 9%/năm”" in plan["told"]["text"]


def test_a_check_that_fails_changes_nothing(monkeypatch):
    template, enough = {"template": "vay-tra-deu"}, {"missing": [], "question": False}
    answers = template, enough, loan()
    (_, plan), _ = ask(monkeypatch, LOAN, *answers, checks=[{"other": 1}])
    assert "Số tháng vay: 60" in plan["told"]["text"]


def test_rows_without_a_name_are_asked_for_again(monkeypatch):
    """Measured 2026-12-28: a table of fees said what was paid and not by whom."""
    template, enough = {"template": "thu-hoc-phi"}, {"missing": [], "question": False}
    request = "Excel học phí lớp vẽ: Na đóng 600 nghìn, mỗi tháng 600 nghìn, học thứ 7"

    def fees(name):
        columns = "ten lop buoi gia giam da ngay ghi_chu".split()
        row = dict.fromkeys(columns) | dict(ten=name, da=600000, ngay="28/12/2026")
        sheet = dict(inputs=dict(thang=600000), rows=[row], size=None)
        return dict(left=[], title="Học phí", unit="", period="", sheets=dict(hp=sheet))

    (built, plan), core = ask(
        monkeypatch, request, template, enough, fees(""), fees("Na")
    )
    assert "Họ và tên học viên" in core.calls[4][0][-1]["content"]
    assert "1 dòng (Na)" in plan["told"]["text"]
    # The day is a Monday; the class is on Saturdays and nobody said when Na paid.
    assert "Ngày đóng" in plan["told"]["text"].split("Còn trống")[1]


@pytest.mark.parametrize(
    "source, names",
    [
        ("Quản lý 2 ki ốt cho thuê", ["Ki ốt 1", "Ki ốt 2"]),
        ("Quản lý 2 phòng trọ", ["Phòng 1", "Phòng 2"]),
    ],
)
def test_rows_are_numbered_with_the_word_of_the_user(source, names):
    sheet = LIBRARY["tien-phong-tro"]["sheets"][0]
    rows = []
    sheet_templates.number_rows(sheet, rows, 2, source)
    assert [row["phong"] for row in rows] == names


def test_a_table_that_leaves_most_out_gives_way_to_another(monkeypatch):
    """Four stalls to let were put into the meter readings of a home (2026-12-28)."""
    enough = {"missing": [], "question": False}
    left = ["Vay 500 triệu", "5 năm", "lãi 9%/năm", "trả đều hằng tháng"]
    empty = loan() | {"left": left}
    empty["sheets"] = {"v": {"inputs": dict.fromkeys(("so", "r", "n"))}}
    picks = {"template": "vay-du-no-giam"}, {"template": "vay-tra-deu"}
    answers = picks[0], enough, empty, picks[1], loan()
    (_, plan), core = ask(monkeypatch, LOAN, *answers)
    assert plan["told"]["template"] == LIBRARY["vay-tra-deu"]["name"]
    assert "vay-du-no-giam" not in json.dumps(core.calls[-3][1])


def test_a_price_in_a_note_goes_into_the_price_column():
    """Measured 2026-12-28: the value of the stock stayed empty beside "giá 95 nghìn"."""
    template = LIBRARY["nhap-xuat-ton"]
    stock, came = template["sheets"][0]["id"], template["sheets"][1]["id"]
    name = sheet_templates.goods_column(template["sheets"][0])["key"]
    price = next(c for c in template["sheets"][0]["columns"] if c["title"] == "Đơn giá")
    sheets = {sheet["id"]: {"inputs": {}, "rows": []} for sheet in template["sheets"]}
    sheets[stock]["rows"] = [{name: "Xi măng"}, {name: "Sơn"}]
    other = sheet_templates.goods_column(template["sheets"][1])["key"]
    sheets[came]["rows"] = [
        {other: "Xi măng", "ghi_chu": "giá 95 nghìn"},
        {other: "Sơn", "ghi_chu": "Giao thứ hai, nợ 2 triệu"},
    ]
    sheet_templates.prices_from_notes(template, {"sheets": sheets})
    assert sheets[stock]["rows"][0][price["key"]] == 95000
    assert price["key"] not in sheets[stock]["rows"][1]
    assert [row["ghi_chu"] for row in sheets[came]["rows"]] == [
        None,
        "Giao thứ hai, nợ 2 triệu",
    ]


def first_rows(key, request, **row):
    """The first row of a template once what the user did not say is gone."""
    template = LIBRARY[key]
    sheet = template["sheets"][0]
    whole = dict.fromkeys(c["key"] for c in sheet_templates.asked_columns(sheet)) | row
    part = {"rows": [whole], "size": None}
    part["inputs"] = {i["key"]: i["label"] for i in sheet_templates.asked_inputs(sheet)}
    raw = dict(title="", unit="", period="", left=[], sheets={sheet["id"]: part})
    today, given = date(2026, 12, 28), document_tools.given_numbers(request)
    for other in template["sheets"][1:]:
        raw["sheets"][other["id"]] = {"inputs": {}, "rows": [], "size": None}
    values, _ = sheet_templates.clean_values(template, raw, request, given, today)
    return values["sheets"][sheet["id"]]


def test_what_is_no_money_and_no_order_day_stays_empty():
    """Measured 2026-12-28: "1 hộp đã trả tiền" was a payment of 1 đồng."""
    request = "anh Long 1 hộp bánh 180 nghìn đã trả tiền, giao 05/01/2027"
    row = dict(khach="anh Long", sl=1, gia=180000, tra=1, ngay="05/01/2027")
    (row,) = first_rows("theo-doi-don-hang", request, **row)["rows"]
    assert row["tra"] is None and (row["sl"], row["gia"]) == (1, 180000)
    assert row["giao"] is not None and row["ngay"] is None


def test_a_label_is_no_answer():
    """Measured 2026-12-28: "Giáo viên: Giáo viên"."""
    request = "Bảng điểm môn học lớp, giáo viên, điểm của Hân"
    part = first_rows("bang-diem-mon", request, ten="Hân")
    assert set(part["inputs"].values()) == {None}


def test_the_words_that_name_the_table_are_not_missing():
    values = {
        "title": "",
        "sheets": {"pt": {"inputs": {}, "rows": [{}] * 6, "size": 6}},
    }
    template = LIBRARY["tien-phong-tro"]
    values["sheets"] = {template["sheets"][0]["id"]: values["sheets"]["pt"]}
    said = ["Quản lý 6 ki ốt cho thuê", "tiền cọc 1 triệu", "chủ nhà cô Thu"]
    kept = sheet_templates.truly_missing(template, values, said)
    assert kept == ["tiền cọc 1 triệu", "chủ nhà cô Thu"]


def test_a_name_that_stands_nowhere_is_found():
    """Measured 2026-12-28: "giáo viên cô Thu" was lost and nobody was told."""
    template = LIBRARY["bang-diem-mon"]
    rows = [{"ten": "Hân", "ghi_chu": "Toán 9, Văn 8"}]
    sheets = {template["sheets"][0]["id"]: {"inputs": {}, "rows": rows}}
    values = {"title": "", "left": [], "sheets": sheets}
    request = "Lập bảng Excel chấm điểm: Hân toán 9 văn 8, giáo viên cô Thu"
    assert sheet_templates.lost_names(template, values, request) == ["giáo viên cô Thu"]
    # The marks stand in the notes only: the table is made for something else.
    assert sheet_templates.mostly_unplaced(template, values, [])
    rows[0]["ck"] = 9.0
    assert not sheet_templates.mostly_unplaced(template, values, [])


def test_a_price_of_one_unit_is_no_whole_cost():
    """Measured 2026-12-28: twelve bags at 310.000 came to 310.000."""
    request = "nuôi gà: cám 12 bao giá 310 nghìn, thuê người 500 nghìn"
    (row,) = first_rows("nong-nghiep", request, viec="Cám", sl=12, khac=310000)["rows"]
    assert (row["gia"], row["khac"]) == (310000, None)
    (row,) = first_rows("nong-nghiep", request, viec="Thuê người", khac=500000)["rows"]
    assert (row["gia"], row["khac"]) == (None, 500000)


def test_an_amount_kept_in_a_note_is_a_fault():
    """Measured 2026-12-28: two wages in a note left the income empty."""
    template = LIBRARY["ngan-sach-gia-dinh"]
    sheet = template["sheets"][0]
    money = [
        c["key"]
        for c in sheet_templates.asked_columns(sheet)
        if c.get("kind") == "money"
    ]
    row = dict.fromkeys(money) | dict(row="v1", ghi_chu="Chồng 18 triệu + Vợ 12 triệu")
    values = {"left": [], "sheets": {sheet["id"]: {"inputs": {}, "rows": [row]}}}
    assert sheet_templates.sums_in_notes(template, values) == [row["ghi_chu"]]
    row[money[0]] = 30000000
    assert sheet_templates.sums_in_notes(template, values) == []


def test_a_fact_in_a_cell_is_not_left_over():
    """Measured 2026-12-28: a bonus in its column was told as having no place."""
    template = LIBRARY["bang-luong"]
    sheet = template["sheets"][0]
    key = next(c["key"] for c in sheet["columns"] if c["title"] == "Thưởng")
    left = ["thưởng Tết mỗi người 1 triệu", "tiền cọc 2 triệu"]
    sheets = {sheet["id"]: {"inputs": {}, "rows": [{key: 1000000}]}}
    values = {"left": left, "sheets": sheets}
    assert sheet_templates.not_repeated(template, values) == ["tiền cọc 2 triệu"]
    values |= {"title": "", "left": []}
    request = "Bảng lương, thưởng Tết mỗi người 1 triệu, quản lý là chị Lan"
    lost = sheet_templates.lost_names(template, values, request)
    assert lost == ["quản lý là chị Lan"]


@pytest.mark.parametrize(
    "missing, used",
    [("phí hồ sơ 2 triệu", True), ("dự phòng 10%", False), ("cột bảo hiểm", False)],
)
def test_an_extra_figure_does_not_cost_the_template(monkeypatch, missing, used):
    """Live 2026-12-28 a fee without a cell gave up the loan table, and no file was made."""
    template, fit = (
        {"template": "vay-tra-deu"},
        {"missing": [missing], "question": False},
    )
    request = f"{LOAN}, {missing}"
    got, _ = ask(monkeypatch, request, template, fit, loan() | {"left": [missing]})
    assert (got is not None) == used
    if used:
        assert f"không có ô riêng cho:** “{missing}”" in got[1]["told"]["text"]


def test_a_question_beside_the_table_is_answered_from_the_results(monkeypatch):
    """Measured 2026-12-28: "cho biết còn dư bao nhiêu" was told as a fact without a cell."""
    template, enough = {"template": "vay-tra-deu"}, {"missing": [], "question": False}
    request = f"{LOAN}, cho biết tổng lãi là bao nhiêu"
    asked = fact("cho biết tổng lãi là bao nhiêu", "asked")
    answer = loan() | {"left": [asked["words"]]}
    for reply, kept in (
        ("Tổng lãi là 122.750.649 đồng.", True),
        ("Lãi 99.999.999.", False),
    ):
        checks = [{"facts": [asked]}]
        answers = template, enough, answer, {"answer": reply}
        (_, plan), core = ask(monkeypatch, request, *answers, checks=checks)
        told = plan["told"]["text"]
        assert told.startswith(reply) == kept
        assert "Tổng cộng, trả lãi: 122.750.649 đồng" in told
        assert "không có ô riêng" not in told
        assert (
            "Tổng cộng, trả lãi = 122.750.649 đồng" in core.calls[-1][0][0]["content"]
        )


def test_a_missing_name_of_a_figure_is_no_missing_column():
    """CORE wrote "phí hồ sơ" without its 2 triệu, and the table was given up."""
    request = "Trả góp 800 triệu trong 10 năm, phí hồ sơ 2 triệu, có cột bảo hiểm"
    assert sheet_files.with_figure("phí hồ sơ", request)
    assert not sheet_files.with_figure("cột bảo hiểm", request)
    assert not sheet_files.with_figure("VAT", "Báo giá 3 máy, VAT 8%")


def test_a_unit_said_once_counts_for_the_whole_list(monkeypatch):
    """Measured 2026-12-28: of "10, 12, 15 và 20 triệu" only the last pay was kept."""
    request = "Bảng lương Excel cho 4 người, lương lần lượt 10, 12, 15 và 20 triệu"
    sheet = LIBRARY["bang-luong"]["sheets"][0]["id"]
    rows = [dict(ten=None, lcb=n * 10**6) for n in (10, 12, 15, 20)]
    answer = dict(title="Bảng lương", unit="", period="", sheets={})
    answer["sheets"][sheet] = {"inputs": {}, "rows": rows, "size": 4}
    template, enough = {"template": "bang-luong"}, {"missing": [], "question": False}
    (_, plan), _ = ask(monkeypatch, request, template, enough, answer, answer)
    assert "Tổng cộng, thực lĩnh: 57.000.000 đồng" in plan["told"]["text"]


def night_shifts(*rows):
    """The rows of the payroll for ten night shifts of one guard, and the sums left over."""
    request = (
        "Bảng lương: Ba 7 triệu, Tư 7 triệu, trực đêm 50 nghìn mỗi ca, Ba trực 10 ca"
    )
    template = LIBRARY["bang-luong"]
    sheet = template["sheets"][0]["id"]
    source = sheet_templates.amounts(request) | {10, 500000}
    raw = {"title": "Bảng lương", "sheets": {sheet: {"rows": list(rows)}}}
    values, _ = sheet_templates.clean_values(template, raw, request, source, TODAY)
    sums = sheet_templates.keep_priced_counts(template, values, request)
    return (
        values["sheets"][sheet]["rows"],
        sums,
        sheet_files.lost_figures(request, values),
    )


def test_a_count_with_a_price_is_no_day_of_work():
    first, second = dict(ten="Ba", lcb=7e6, cong=10), dict(ten="Tư", lcb=7e6)
    (ba, _), sums, lost = night_shifts(first, second)
    assert ba["cong"] is None and lost == [50000]
    assert sums == ["50.000 đồng × 10 ca = 500.000 đồng"]


def test_the_sum_of_a_price_and_a_count_goes_to_whom_it_is_said_of():
    first, second = dict(ten="Ba", lcb=7e6, pc=5e5), dict(ten="Tư", lcb=7e6, pc=5e5)
    (ba, tu), sums, lost = night_shifts(first, second)
    assert (ba["pc"], tu["pc"]) == (500000, None) and not sums and not lost


def test_a_fact_with_a_figure_is_no_question(monkeypatch):
    """CORE called "Ba trực 10 ca" a question, and nobody was told that it had no cell."""
    template, enough = {"template": "vay-tra-deu"}, {"missing": [], "question": False}
    asked = fact("ân hạn 6 tháng", "asked")
    request = f"{LOAN}, ân hạn 6 tháng"
    answers = template, enough, loan(), loan()
    checks = [{"facts": [asked]}, {"facts": [asked]}]
    (_, plan), _ = ask(monkeypatch, request, *answers, checks=checks)
    assert "không có ô riêng cho:** “ân hạn 6 tháng”" in plan["told"]["text"]


def test_a_monthly_pay_is_no_price_for_an_hour():
    """Measured 2026-12-28: twelve extra hours at six million came to 72 million."""
    request = "Lương Lan 6 triệu, Mai 25 nghìn một giờ"
    rows = first_rows("bang-luong-theo-gio", request, ten="Lan", gia=6000000)["rows"]
    assert rows[0]["gia"] is None


def told_results(key, inputs=None, rows=(), size=None):
    """What the formulas of the first sheet of a template come to."""
    template = LIBRARY[key]
    sheet = template["sheets"][0]
    empty = {column["key"]: None for column in sheet_templates.asked_columns(sheet)}
    part = dict(inputs=inputs or {}, rows=[empty | row for row in rows], size=size)
    sheet_templates.number_rows(sheet, part["rows"], size, "")
    values = {"title": "", "unit": "", "period": "", "left": []}
    values["sheets"] = {sheet["id"]: part}
    totals, lines = sheet_templates.results(template, values, TODAY)
    return dict(totals) | dict(lines)


def test_people_without_a_name_share_the_costs():
    """Measured 2026-12-28: four million for four people came to two million each."""
    rows = [dict(ten="An", da=2400000), dict(ten="Bình", da=1600000)]
    told = told_results("chia-tien-nhom", rows=rows, size=4)
    assert told["An, phần phải chịu"] == told["Người 4, phần phải chịu"]
    assert told["Người 4, phần phải chịu"] == "1.000.000 đồng"
    assert told["Bình, được nhận lại"] == "600.000 đồng"
    assert "Bình, phải đóng thêm" not in told


def test_what_one_person_paid_for_several_things_is_added():
    """Measured 2026-12-29: the second amount of a person was in nobody's share."""
    template = LIBRARY["chia-tien-nhom"]
    said = (
        "xe 4 triệu Nam trả, khách sạn 6 triệu Linh trả, ăn 3 triệu 500 nghìn Nam trả"
    )
    rows = [
        dict(ten="Nam", da=[4000000, 3500000, 999], ghi_chu=None),
        dict(ten="Linh", da=[6000000], ghi_chu=None),
    ]
    left = ["ăn 3 triệu 500 nghìn Nam trả"]
    raw = dict(title="Chia tiền", unit="", period="", left=left)
    raw["sheets"] = {"ct": dict(size=None, rows=rows)}
    given = document_tools.given_numbers(said) | amounts(said)
    values, dropped = sheet_templates.clean_values(template, raw, said, given, TODAY)
    paid = [row["da"] for row in values["sheets"]["ct"]["rows"]]
    assert paid == [7500000, 6000000] and dropped == 1
    assert not sheet_files.lost_figures(said, values) and not values["left"]
    held = sheet_templates.contents(template, values)
    assert "7.500.000 đồng (4.000.000 đồng + 3.500.000 đồng)" in held


def test_a_room_pays_for_power_and_water_without_a_rent():
    rows = [
        dict(phong=f"Phòng {n}", d2=used) for n, used in ((1, 80), (2, 120), (3, 95))
    ]
    told = told_results("tien-phong-tro", dict(gd=3500, gk=80000), rows)
    assert told["Tổng cộng, tiền nước"] == "240.000 đồng"
    assert told["Tổng cộng, phải trả"] == "1.272.500 đồng"


def test_money_is_no_quantity():
    """A sale of 120 million is not 120 million pieces."""
    columns = [dict(key="sl", kind="number"), dict(key="tien", kind="money")]
    row = dict(sl=120000000, tien=120000000)
    sheet_templates.without_money_counts(row, columns, "Hà Nội bán 120 triệu")
    assert row == dict(sl=None, tien=120000000)
    row = dict(sl=1000, tien=1000)
    sheet_templates.without_money_counts(row, columns, "1000 viên, 1000 đồng")
    assert row["sl"] == 1000


def test_a_wage_by_the_day_takes_the_advance_once():
    """Measured 2026-12-29: without a template CORE took the advance of Tuấn off twice."""
    rows = [
        dict(ten="Hiền", cong=26, gia=320000, thuong=500000),
        dict(ten="Tuấn", cong=24, gia=350000, tu=1000000),
    ]
    told = told_results("luong-cong-nhat", rows=rows)
    assert told["Hiền, thực lĩnh"] == "8.820.000 đồng"
    assert told["Tuấn, thực lĩnh"] == "7.400.000 đồng"


def test_each_deposit_has_its_own_rate_and_term():
    """Measured 2026-12-29: the savings sheet had room for one of the two deposits."""
    rows = [
        dict(ten="Khoản 1", so=200000000, r=0.052, n=12),
        dict(ten="Khoản 2", so=100000000, r=0.046, n=6),
    ]
    told = told_results("tiet-kiem-nhieu-khoan", rows=rows)
    assert told["Khoản 1, tiền lãi"] == "10.400.000 đồng"
    assert told["Tổng cộng, tiền lãi"] == "12.700.000 đồng"
    assert told["Tổng cộng, nhận khi đến hạn"] == "312.700.000 đồng"


def test_savings_paid_in_once_earn_simple_interest():
    once = told_results("tiet-kiem", dict(so=200000000, r=0.055, n=12))
    assert once["Tổng cộng, tiền lãi"] == "11.000.000 đồng"
    assert once["Kỳ cuối, số dư cuối tháng"] == "211.000.000 đồng"
    monthly = told_results("tiet-kiem", dict(so=0, them=1000000, r=0.06, n=3))
    # 0 + 5.000 + 10.025
    assert monthly["Tổng cộng, tiền lãi"] == "15.025 đồng"


def test_a_day_named_by_its_weekday_stands_in_the_table():
    """Measured 2026-12-28: "thứ Hai tổ 1" was called missing beside 28/12/2026."""
    template = LIBRARY["lich-truc"]
    sheet = template["sheets"][0]["id"]
    monday = (TODAY - sheet_templates.FIRST_DAY).days
    columns = template["sheets"][0]["columns"]
    keys = {c["title"]: c["key"] for c in columns}
    rows = [{c["key"]: None for c in columns} | {keys["Ngày"]: monday}]
    rows[0][keys["Người trực"]] = "Tổ 1"
    values = {"title": "", "unit": "", "period": "", "left": []}
    values["sheets"] = {sheet: {"inputs": {}, "rows": rows, "size": None}}
    said = ["thứ Hai tổ 1", "thứ Ba tổ 2"]
    assert sheet_templates.truly_missing(template, values, said) == ["thứ Ba tổ 2"]


def test_a_row_that_only_repeats_the_others_goes():
    rows = [
        dict(ca="Trực", ten="Tổ 1"),
        dict(ca="Trực", ten="Tổ 2"),
        dict(ca="Trực", ten=None),
    ]
    assert sheet_templates.without_echoes(rows) == rows[:2]
    same = [dict(ten=None, lcb=7), dict(ten=None, lcb=7)]
    assert sheet_templates.without_echoes(same) == same


def test_a_day_typed_by_core_is_checked_against_the_named_day():
    request = "Lịch trực: thứ Hai tổ 1, thứ Ba tổ 2"
    rows = first_rows("lich-truc", request, ngay="28/12/2026", ten="tổ 1")["rows"]
    assert rows[0]["ngay"] == (TODAY - sheet_templates.FIRST_DAY).days


def test_a_price_a_room_is_no_sum_to_add():
    """Measured 2026-12-28: five rooms became two, each with 100.000 of other costs."""
    request = "5 phòng trọ, giá phòng 2,5 triệu, nước 100 nghìn mỗi phòng"
    assert not sheet_templates.told_sums(LIBRARY["tien-phong-tro"], request)
    assert sheet_templates.told_sums(LIBRARY["bang-luong"], request)


def test_rooms_with_the_same_rent_stay():
    template = LIBRARY["tien-phong-tro"]
    sheet = template["sheets"][0]["id"]
    request = "5 phòng trọ, giá phòng 2,5 triệu"
    rows = [dict(phong=f"Phòng {n}", tp=2500000) for n in range(1, 6)]
    raw = {"title": "Trọ", "sheets": {sheet: {"inputs": {}, "rows": rows, "size": 5}}}
    given = {5, 2500000}
    values, _ = sheet_templates.clean_values(template, raw, request, given, TODAY)
    names = [row["phong"] for row in values["sheets"][sheet]["rows"]]
    assert names == [f"Phòng {n}" for n in range(1, 6)]


@pytest.mark.parametrize(
    "words, kept", [("phí hồ sơ 2 triệu", None), ("trả trước 2 triệu", 2000000)]
)
def test_a_fee_is_no_down_payment(words, kept):
    request = f"Mua xe 300 triệu trả góp 36 tháng, {words}"
    template = LIBRARY["vay-tra-deu"]
    sheet = template["sheets"][0]["id"]
    raw = {"title": "Trả góp", "sheets": {sheet: {"inputs": {"truoc": 2000000}}}}
    given = {2000000, 300000000, 36}
    values, _ = sheet_templates.clean_values(template, raw, request, given, TODAY)
    assert values["sheets"][sheet]["inputs"]["truoc"] == kept
    assert values["left"] == ([] if kept else [words])


def test_a_price_without_a_count_is_told_or_counts_once():
    rows = [dict(nd="Vé máy bay", gia=3200000), dict(nd="Khách sạn", sl=3, gia=700000)]
    told = told_results("cong-tac-phi", rows=rows)
    assert "5.300.000 đồng" in told.values()
    template = LIBRARY["so-ban-hang"]
    sheet = template["sheets"][0]
    name = sheet_templates.goods_column(sheet)["key"]
    empty = {c["key"]: None for c in sheet_templates.asked_columns(sheet)}
    part = dict(inputs={}, rows=[empty | {name: "Bánh", "gia": 20000}], size=None)
    values = {"sheets": {sheet["id"]: part}}
    assert sheet_templates.without_count(template, values) == ["Bánh (thiếu số lượng)"]


GUESTS = "Excel khách mời đám cưới: gia đình chú Tám 5 người, cô Lành 2 người"


def guests(event="Đám cưới"):
    """What CORE fills into the list of guests."""
    names = [("Gia đình chú Tám", 5), ("Cô Lành", 2)]
    empty = dict(qh=None, dt=None, ban=None, xn=None, qua=None, ghi_chu=None)
    rows = [dict(empty, ten=name, so=count) for name, count in names]
    part = dict(inputs=dict(sk=event, ngay=None, dd=None), rows=rows, size=None)
    return dict(title="Khách mời", unit="", period="", left=[], sheets=dict(km=part))


def chart(kind="column", **more):
    """The answer about a chart of the guests."""
    return dict(
        type=kind,
        names="Khách mời › Họ và tên",
        values=["Khách mời › Số người đi"],
        **more,
    )


def test_a_chart_the_user_asks_for_is_drawn_from_the_cells(monkeypatch):
    """Most templates have no chart; asking for one no longer gives up the template."""
    fit = {"missing": ["biểu đồ cột"], "question": False}
    asks = {"facts": [dict(words="biểu đồ cột", label="", stands="asked")]}
    answers = {"template": "khach-moi"}, fit, guests(), chart()
    built, _ = ask(monkeypatch, GUESTS + ", vẽ biểu đồ cột", *answers, checks=[asks])
    (drawn,) = built[0]["sheets"][0]["charts"]
    assert drawn["type"] == "column" and drawn["titles_from_data"]
    assert drawn["title"] == "Số người đi theo họ và tên"
    assert "Đã vẽ theo yêu cầu: biểu đồ cột" in built[1]["told"]["text"]


def test_a_chart_that_can_not_be_drawn_leaves_the_template(monkeypatch):
    """The ordinary plan can still draw it."""
    fit = {"missing": ["biểu đồ cột"], "question": False}
    answers = {"template": "khach-moi"}, fit, guests(), TimeoutError()
    built, _ = ask(monkeypatch, GUESTS + ", vẽ biểu đồ cột", *answers)
    assert built is None


def test_no_chart_is_drawn_when_the_user_wants_none(monkeypatch):
    """ "Không cần biểu đồ" names a chart too."""
    fit = {"missing": [], "question": False}
    answers = {"template": "khach-moi"}, fit, guests(), chart("none")
    built, _ = ask(monkeypatch, GUESTS + ", không cần biểu đồ", *answers)
    assert built[0]["sheets"][0]["charts"] == []


def test_a_chart_shows_one_part_and_only_filled_columns():
    """A pie over the whole budget would count the totals; “Thực tế” was still empty."""
    template = sheet_templates.library()["ngan-sach-gia-dinh"]
    rows = [dict(row="r1", kh=5_000_000), dict(row="r2", kh=8_000_000)]
    values = dict(sheets=dict(ns=dict(inputs={}, rows=rows)))
    held = sheet_charts.choices(template, values)
    assert not any("Thực tế" in label for label in held["values"])
    assert [*held["parts"]] == ["Ngân sách › Thu nhập", "Ngân sách › Chi tiêu"]
    answer = dict(
        type="pie",
        names="Ngân sách › Khoản mục",
        values=["Ngân sách › Dự định"],
        part="Ngân sách › Chi tiêu",
    )
    values["charts"] = sheet_charts.specs(template, held, answer)
    (sheet,) = sheet_templates.workbook(template, values)["sheets"]
    first, last = re.findall(r"\d+", sheet["charts"][0]["data"])
    names = [sheet["rows"][n - 1][0]["value"] for n in range(int(first), int(last) + 1)]
    assert names[0] == "Tiền nhà, trả góp" and names[-1] == "Chi khác"


def test_every_template_with_figures_can_have_a_chart():
    """What the host offers can always be written and passes the check of a workbook."""
    for template in sheet_templates.library().values():
        held = sheet_charts.choices(template, {})
        if not held["values"]:
            continue
        label = next(iter(held["values"]))
        home = held["values"][label][0]
        names = next((k for k, v in held["names"].items() if v[0] == home), None)
        part = next((k for k, v in held["parts"].items() if v[0] == home), None)
        answer = dict(type="column", names=names, values=[label], part=part)
        charts = sheet_charts.specs(template, held, answer)
        if held["values"][label] != held["names"][names]:
            assert charts, template["id"]
        built(template, {"charts": charts})


def test_a_guest_is_no_part_of_the_name_of_the_event(monkeypatch):
    """ "Đám cưới: gia đình chú Tám 5 người" names a wedding, then its first guest."""
    fit = {"missing": [], "question": False}
    filled = guests("Đám cưới gia đình chú Tám")
    built, _ = ask(monkeypatch, GUESTS, {"template": "khach-moi"}, fit, filled)
    assert "Sự kiện: Đám cưới;" in built[1]["told"]["text"]


def test_a_rate_with_its_own_column_is_not_missing():
    """ "hoa hồng 5%" goes under “Tỷ lệ hoa hồng”; a VAT line has no place there."""
    template = sheet_templates.library()["doanh-so-nhan-vien"]
    assert sheet_templates.has_rate(template, "hoa hồng 5%")
    assert not sheet_templates.has_rate(template, "VAT 8%")
    assert not sheet_templates.has_rate(template, "10%")


def test_a_quotient_is_no_amount_left_out_of_the_total():
    """The cost of an advert was in the total although its orders were not counted."""
    template = sheet_templates.library()["chi-phi-quang-cao"]
    page = dict(inputs={}, rows=[dict(kenh="Google", cp=15_000_000)])
    values = dict(sheets={template["sheets"][0]["id"]: page})
    assert sheet_templates.without_count(template, values) == []


def test_an_answer_keeps_the_sentences_with_figures():
    """The others only comment on them."""
    told = "Bạn còn dư 12.000.000 đồng. Đây là con số rất tốt."
    assert sheet_files.to_the_point(told) == "Bạn còn dư 12.000.000 đồng."
    assert sheet_files.to_the_point("Bạn cần điền giá.") == "Bạn cần điền giá."


@pytest.mark.parametrize(
    "source,counts",
    [
        ("thuốc ngủ nửa viên tối, canxi hai viên trưa", {0.5, 2.0}),
        ("làm 2 tiếng rưỡi", {2.5}),
        ("thuoc ngu nua vien toi, ba hop sua", {0.5, 3.0}),
        ("bà Ba họp thứ ba năm 2026", set()),
    ],
)
def test_counts_written_as_words_are_given(source, counts):
    assert sheet_templates.spoken_counts(source) == counts


def test_a_result_names_the_group_of_its_column():
    """Measured 2026-12-29: "bhxh" was told twice, without saying who pays."""
    column = dict(title="BHXH", group="Công ty đóng")
    assert sheet_templates.spoken_title(column) == "BHXH (công ty đóng)"
    assert sheet_templates.spoken_title(dict(title="Tiền thuê")) == "tiền thuê"


def test_a_figure_that_fills_a_cell_is_no_number_of_rows():
    """Measured 2026-12-29: pills for 30 days made a list of 30 medicines on two pages."""
    source = "lịch uống thuốc: canxi 1 viên trưa, thuốc ngủ nửa viên tối, uống 30 ngày"
    columns = sheet_templates.asked_columns(LIBRARY["lich-uong-thuoc"]["sheets"][0])
    empty = {column["key"]: None for column in columns}
    rows = [
        empty | dict(ten="Canxi", trua=1, so=30),
        empty | dict(ten="Thuốc ngủ", toi=0.5, so=30),
    ]
    sheets = {"u": dict(inputs={"ai": ""}, rows=rows, size=30)}
    kept = cleaned("lich-uong-thuoc", {"sheets": sheets}, source)["sheets"]["u"]
    assert kept["size"] is None
    assert [(row["trua"], row["toi"]) for row in kept["rows"]] == [
        (1, None),
        (None, 0.5),
    ]


def test_the_line_of_a_chart_is_straight():
    """A curve fell below zero between two months that had no loss."""
    chart = dict(type="line", data="B1:B4", categories="A2:A4", anchor="D2")
    rows = [["Tháng", "Lãi"], ["1", 5], ["2", 60], ["3", 0]]
    cells = [[dict(value=value) for value in row] for row in rows]
    plan = validate_plan(
        "xlsx", dict(title="Lãi", sheets=[dict(name="Lãi", rows=cells, charts=[chart])])
    )
    data, _, _ = build_xlsx(plan)
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        assert b'smooth val="0"' in package.read("xl/charts/chart1.xml")


def test_a_day_the_table_works_out_has_its_place():
    """Measured 2026-12-29: "trả 5/1" was said to have no cell beside a cell with 05/01."""
    template = LIBRARY["cho-thue"]
    sheet = template["sheets"][0]
    columns = sheet_templates.asked_columns(sheet)
    empty = {column["key"]: None for column in columns}
    source = "váy cưới A thuê ngày 3/1 trả 5/1 giá 500 nghìn một ngày khách Hoa"
    by_title = {column["title"]: column["key"] for column in columns}
    row = {
        by_title["Người thuê"]: "Hoa",
        by_title["Ngày thuê"]: "03/01/2027",
        "ngay_den": "05/01/2027",
    }
    part = dict(rows=[empty | row], size=None)
    if inputs := sheet_templates.asked_inputs(sheet):
        part["inputs"] = {item["key"]: None for item in inputs}
    values = cleaned("cho-thue", {"sheets": {sheet["id"]: part}}, source)
    assert values["sheets"][sheet["id"]]["rows"][0]["ngay"] == 2
    found = sheet_templates.results(template, values, TODAY)
    left = ["trả 5/1", "trả 6/1", "cọc 2 triệu ngày 5/1", "giao tận nhà"]
    assert sheet_templates.without_reached_days(left, found) == left[1:]


def test_a_summary_lists_every_pair_of_its_data():
    """Measured 2026-12-29: two of four pairs were listed, 10 of 21 million."""
    template = LIBRARY["tong-hop-hai-chieu"]
    sold = [("Lan", "Áo", 5), ("Lan", "Quần", 3), ("Minh", "áo", 7), ("Lan", "áo", 2)]
    rows = [dict(nhom=who, mon=what, tien=much) for who, what, much in sold]
    values = {"sheets": {s["id"]: dict(rows=[]) for s in template["sheets"]}}
    values["sheets"]["d"]["rows"] = rows
    values["sheets"]["hc"]["rows"] = [
        dict(nhom="Lan", mon="Quần"),
        dict(nhom="Minh", mon=None),
    ]
    sheet_templates.list_groups(template, values)
    pairs = [(r["nhom"], r["mon"]) for r in values["sheets"]["hc"]["rows"]]
    assert pairs == [("Lan", "Áo"), ("Lan", "Quần"), ("Minh", "áo")]
    assert [r["mon"] for r in values["sheets"]["mh"]["rows"]] == ["Áo", "Quần"]
    assert values["sheets"]["d"]["rows"] == rows
    values["sheets"]["th"]["rows"] = [dict(nhom="Tháng 10")]
    sheet_templates.list_groups(template, values)
    assert [r["nhom"] for r in values["sheets"]["th"]["rows"]] == ["Lan", "Minh"]


def test_a_figure_with_the_word_of_an_empty_column_is_missed():
    """Measured 2026-12-29: the ages of three patients were left out without a word."""
    template = LIBRARY["phong-kham"]
    values = {"sheets": {s["id"]: dict(rows=[]) for s in template["sheets"]}}
    rows = values["sheets"]["k"]["rows"]
    said = "chị Lan 34 tuổi đau họng 200 nghìn, bé Bin 5 tuổi"
    assert sheet_templates.lost_measures(template, values, said) == []
    rows += [dict(ten="Chị Lan", kham=200000), dict(ten="Bé Bin")]
    assert sheet_templates.lost_measures(template, values, said) == [
        "34 tuổi",
        "5 tuổi",
    ]
    rows[0]["tuoi"], rows[1]["tuoi"] = 34, 5
    assert sheet_templates.lost_measures(template, values, said) == []
