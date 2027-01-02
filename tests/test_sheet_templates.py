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
    template = json.loads(json.dumps(LIBRARY["hkd-doanh-thu-s1a"]))
    long = "Người đại diện hộ kinh doanh"
    template["sheets"][0]["signs"] = ["Người lập biểu", long]
    (sheet,) = sheet_templates.workbook(template, {})["sheets"]
    signs = {
        cell["value"]: (number, bool(cell.get("wrap")))
        for number, row in enumerate(sheet["rows"], 1)
        for cell in row
        if cell.get("value") in ("Người lập biểu", long)
    }
    number, wrapped = signs[long]
    assert wrapped and not signs["Người lập biểu"][1]
    assert dict(sheet["layout"]["heights"])[number] > 30


OFFICIAL = [
    (key, sheet)
    for key, template in LIBRARY.items()
    for sheet in template["sheets"]
    if re.search(r"Thông tư (99|152)/2025", sheet.get("form") or "")
]


@pytest.mark.parametrize("key,sheet", OFFICIAL)
def test_the_forms_of_the_law_are_signed_as_the_law_prints_them(key, sheet):
    """Read from the Official Gazette on 2026-12-31."""
    if "152/2025" in sheet["form"]:
        assert sheet["signs"] == ["Người đại diện hộ kinh doanh, cá nhân kinh doanh"]
    else:
        first = "Người lập" if "B 0" in sheet["form"] else "Người ghi sổ"
        law = "Người đại diện theo pháp luật"
        assert sheet["signs"] == [first, "Kế toán trưởng", law]
    drawn = next(
        s
        for s in sheet_templates.workbook(LIBRARY[key], {})["sheets"]
        if s["name"] == sheet["name"]
    )
    dated, signed = (
        next(
            (number, place)
            for number, row in enumerate(drawn["rows"])
            for place, cell in enumerate(row)
            if cell.get("value") == text
        )
        for text in (sheet_templates.DATED, sheet["signs"][-1])
    )
    assert signed == (dated[0] + 1, dated[1]) and dated[1] > 0


def test_the_costs_of_a_household_are_added_up_in_the_groups_of_the_law():
    key, names = "hkd-doanh-thu-chi-phi", LIBRARY["hkd-doanh-thu-chi-phi"]["sheets"]
    groups = next(c["options"] for c in names[2]["columns"] if c["key"] == "nhom")
    costs = [(groups[0], 30_000_000), (groups[3], 2_000_000), (None, 500_000)]
    values = {
        "sheets": {
            "dt": {"rows": [{"dien_giai": "Bán hàng", "tien": 50_000_000}]},
            "tn": {"inputs": {"ts": 0.15}},
            "cp": {
                "rows": [
                    {"dien_giai": "Khoản", "nhom": group, "tien": amount}
                    for group, amount in costs
                ]
            },
        }
    }
    totals, _ = sheet_templates.results(LIBRARY[key], values, TODAY)
    found = {
        name[:2]: value.removesuffix(" đồng")
        for name, value in totals
        if name[1:2] in ").."
    }
    assert found["1."] == "50.000.000" and found["2."] == "32.500.000"
    # A cost without a group is counted with the other ones, never lost.
    assert (found["a)"], found["d)"], found["e)"]) == (
        "30.000.000",
        "2.000.000",
        "500.000",
    )
    assert found["3."] == "17.500.000" and found["4."] == "2.625.000"


def test_core_reads_every_choice_it_has_to_make():
    """Measured 2026-12-31: unseen choices put each cost of a shop under the loan interest."""
    for template in LIBRARY.values():
        task = sheet_templates.instructions(template)
        for sheet in template["sheets"]:
            if "count" in sheet["rows"]:
                continue
            for column in sheet_templates.asked_columns(sheet):
                for option in column.get("options", ()):
                    assert f"“{option}”" in task, (template["id"], option)


@pytest.mark.parametrize(
    "key,sheet,name",
    [
        ("hkd-doanh-thu-chi-phi", "cp", "dien_giai"),
        ("nhap-xuat-ton", "nhap", "ten"),
        ("ban-hang-tra-gia", "bh", "ma"),
    ],
)
def test_the_number_of_a_voucher_names_no_row(key, sheet, name):
    part = next(s for s in LIBRARY[key]["sheets"] if s["id"] == sheet)
    assert sheet_templates.name_column(part)["key"] == name


@pytest.mark.parametrize(
    "source,value,kept",
    [
        ("thuê mặt bằng 10 triệu, thuế suất 15%", 10, None),
        ("tiền nhà 10tr", 10, None),
        ("vay 10 triệu, lãi 10%", 10, 0.1),
        ("giảm 10 phần trăm", 10, 0.1),
        ("thuế suất 10", 10, 0.1),
        ("lãi suất 8,5", 8.5, 0.085),
        ("lãi suất 8,5%", 8.5, 0.085),
        ("lãi suất 7,0%", 7, 0.07),
    ],
)
def test_an_amount_of_money_is_no_rate(source, value, kept):
    given = document_tools.given_numbers(source) | {value}
    cleaner = sheet_templates.Cleaner(source, {float(n) for n in given}, TODAY)
    assert cleaner.held({"kind": "rate"}, value) == kept


@pytest.mark.parametrize(
    "source,value,kept",
    [
        ("sổ tháng 1/2027: doanh thu 95 triệu", "01/01/2027", False),
        ("sổ tháng 1/2027: ngày 5 bán 3 triệu", "05/01/2027", True),
        ("bán 3 triệu ngày 1/1/2027", "01/01/2027", True),
    ],
)
def test_a_month_gives_no_voucher_its_day(source, value, kept):
    given = {float(n) for n in document_tools.given_numbers(source)}
    cleaner = sheet_templates.Cleaner(source, given, TODAY)
    column = next(
        c
        for c in LIBRARY["hkd-doanh-thu-chi-phi"]["sheets"][2]["columns"]
        if c["key"] == "ngay_ct"
    )
    assert (cleaner.held(column, value) is not None) is kept


def test_a_group_without_a_cost_is_no_row():
    source = "quán cơm Bảy Lành: tiền thực phẩm 48 triệu"
    empty = {"so_ct": None, "ngay_ct": None, "dien_giai": "", "tien": None}
    row = {**empty, "dien_giai": "Tiền thực phẩm", "tien": 48_000_000}
    groups = LIBRARY["hkd-doanh-thu-chi-phi"]["sheets"][2]["columns"][3]["options"]
    raw = {
        "sheets": {
            "cp": {
                "size": None,
                "rows": [{**row, "nhom": groups[0]}, {**empty, "nhom": groups[5]}],
            }
        }
    }
    kept = cleaned("hkd-doanh-thu-chi-phi", raw, source)["sheets"]["cp"]["rows"]
    assert [one["dien_giai"] for one in kept] == ["Tiền thực phẩm"]


def test_a_workbook_is_in_times_new_roman_everywhere():
    template = LIBRARY["bao-cao-tinh-hinh-tai-chinh"]
    content, *_ = build_xlsx(
        validate_plan("xlsx", sheet_templates.workbook(template, {}))
    )
    with zipfile.ZipFile(io.BytesIO(content)) as package:
        styles = package.read("xl/styles.xml").decode()
        theme = package.read("xl/theme/theme1.xml").decode()
    assert set(re.findall(r'<name val="([^"]+)"', styles)) == {"Times New Roman"}
    assert 'latin typeface="Times New Roman"' in theme
    assert 'latin typeface="Calibri"' not in theme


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
        self.columns = []

    async def plan(self, messages, schema=None, **_):
        if "columns" in (schema or {}).get("properties", ()):
            return json.dumps({"columns": self.columns}), None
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
        given=(),
        read=False,
        attachments=(),
    )
    tools = SimpleNamespace(clock=lambda: now, app=None)
    return asyncio.run(sheet_files.templated_sheet(tools, call)), core


LOAN = "Vay 500 triệu trong 5 năm lãi 9%/năm trả đều hằng tháng, làm Excel"


def fit(*missing, kind="rule", title="", money="none", question=False):
    """What CORE answers on the template: the words without a place, or none."""
    return dict(
        needs=[
            dict(words=words, kind=kind, title=title, place=sheet_files.NOWHERE)
            for words in missing
        ],
        money=money,
        question=question,
    )


def loan(**inputs):
    """An answer for the loan template."""
    sheet = LIBRARY["vay-tra-deu"]["sheets"][0]["id"]
    whole = {"so": 500000000, "r": 9, "n": 60, **inputs}
    return dict(
        title="Lịch trả góp", unit="", period="", sheets={sheet: {"inputs": whole}}
    )


def test_a_request_becomes_a_templated_workbook(monkeypatch):
    template, enough = {"template": "vay-tra-deu"}, fit()
    (decoded, plan), core = ask(monkeypatch, LOAN, template, enough, loan())
    assert len(core.calls) == 4
    cells = [cell["value"] for row in plan["sheets"][0]["rows"] for cell in row]
    assert {500000000, 0.09, 60} <= {c for c in cells if not isinstance(c, str)}
    assert "Lịch trả góp đều" in plan["review"][0]
    assert decoded["title"] == "Lịch trả góp"


def test_an_amount_left_out_is_asked_for_once_more_and_then_told(monkeypatch):
    template, enough = {"template": "vay-tra-deu"}, fit()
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
        fit("dự phòng 10%"),
        {"template": sheet_files.OTHER},
    )
    got, core = ask(monkeypatch, request, *answers)
    assert got is None and len(core.calls) == 3


def test_what_one_template_lacks_the_next_one_may_have(monkeypatch):
    """Measured 2026-12-29: sales by seller and by goods ended without any template."""
    lacking = fit("trả đều hằng tháng")
    enough = fit()
    answers = {"template": "so-cho-vay"}, lacking, {"template": "vay-tra-deu"}, enough
    (_, plan), core = ask(monkeypatch, LOAN, *answers, loan())
    assert "Lịch trả góp đều" in plan["review"][0]
    offered = core.calls[2][1]["properties"]["template"]["enum"]
    assert "so-cho-vay" not in offered and "vay-tra-deu" in offered
    lacking = fit("trong 5 năm")
    got, core = ask(monkeypatch, LOAN, *answers[:3], lacking)
    assert got is None and len(core.calls) == 4


def test_a_template_that_loses_several_amounts_is_not_used(monkeypatch):
    template, enough = {"template": "vay-tra-deu"}, fit()
    request = LOAN + ", phí hồ sơ 2 triệu, bảo hiểm 3 triệu"
    got, core = ask(monkeypatch, request, template, enough, loan(), loan())
    assert got is None and len(core.calls) == 7


def test_a_missing_part_core_made_up_does_not_count(monkeypatch):
    template, invented = (
        {"template": "vay-tra-deu"},
        fit("phí trả trước hạn"),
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
    template, enough = {"template": "vay-tra-deu"}, fit()
    request = LOAN + ", bắt đầu từ 01/01/2027"
    answers = template, enough, loan(ngay=None), loan(ngay="01/01/2027")
    (_, plan), core = ask(monkeypatch, request, *answers)
    assert "01/01/2027" in core.calls[4][0][-1]["content"]
    assert "Ngày bắt đầu vay: 01/01/2027" in plan["told"]["text"]


def test_the_host_describes_the_workbook(monkeypatch):
    """Live 2026-12-28 the model told of columns the loan table did not have."""
    template, enough = {"template": "vay-tra-deu"}, fit()
    (_, plan), _ = ask(monkeypatch, LOAN, template, enough, loan())
    told = plan["told"]["text"]
    assert "giá mua: 500.000.000 đồng; Lãi suất một năm: 9%; Số tháng vay: 60" in told
    assert "Còn trống, bạn điền khi có: Ngày bắt đầu vay" in told
    asked = fit(question=True)
    # No answer to the question comes: the file is still described.
    (_, plan), _ = ask(monkeypatch, LOAN, template, asked, loan(), {"answer": ""})
    assert plan["told"]["text"].startswith("- Đã ghi vào bảng")


def fact(words, stands, label=""):
    """One line of the comparison with the user's words."""
    return dict(words=words, label=label, stands=stands)


def test_a_fact_the_comparison_misses_is_filled_in_again_and_then_told(monkeypatch):
    """Measured 2026-12-28: six months without repaying were left out in silence."""
    template, enough = {"template": "vay-tra-deu"}, fit()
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
    template, enough = {"template": "vay-tra-deu"}, fit()
    found = [fact("Vay 500 triệu", "none"), fact("phí 9 triệu", "none")]
    found += [fact("5 năm", "wrong"), fact("làm Excel", "none")]
    answers = template, enough, loan()
    (_, plan), core = ask(monkeypatch, LOAN, *answers, checks=[{"facts": found}])
    assert len(core.calls) == 4 and "không có ô" not in plan["told"]["text"]


def test_a_fact_in_the_wrong_place_is_told(monkeypatch):
    template, enough = {"template": "vay-tra-deu"}, fit()
    odd = {"facts": [fact("lãi 9%/năm", "wrong", "Số tháng vay")]}
    answers = template, enough, loan(), loan()
    (_, plan), _ = ask(monkeypatch, LOAN, *answers, checks=[odd, odd])
    assert "nằm sai ô:** “lãi 9%/năm”" in plan["told"]["text"]


def test_a_check_that_fails_changes_nothing(monkeypatch):
    template, enough = {"template": "vay-tra-deu"}, fit()
    answers = template, enough, loan()
    (_, plan), _ = ask(monkeypatch, LOAN, *answers, checks=[{"other": 1}])
    assert "Số tháng vay: 60" in plan["told"]["text"]


def test_rows_without_a_name_are_asked_for_again(monkeypatch):
    """Measured 2026-12-28: a table of fees said what was paid and not by whom."""
    template, enough = {"template": "thu-hoc-phi"}, fit()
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
    enough = fit()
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
    template = {"template": "vay-tra-deu"}
    answer = fit(missing, kind="extra" if used else "column")
    request = f"{LOAN}, {missing}"
    got, _ = ask(monkeypatch, request, template, answer, loan() | {"left": [missing]})
    assert (got is not None) == used
    if used:
        assert f"không có ô riêng cho:** “{missing}”" in got[1]["told"]["text"]


def test_a_question_beside_the_table_is_answered_from_the_results(monkeypatch):
    """Measured 2026-12-28: "cho biết còn dư bao nhiêu" was told as a fact without a cell."""
    template, enough = {"template": "vay-tra-deu"}, fit()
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


def test_core_can_only_name_places_the_template_has():
    template = LIBRARY["vay-tra-deu"]
    need = sheet_files.fit_schema(template)["properties"]["needs"]["items"]
    places = need["properties"]["place"]["enum"]
    assert places[-1] == sheet_files.NOWHERE and len(places) == len(set(places)) > 3
    # The words of the task hold no example a small model could copy as an answer.
    assert "bảo hành" not in sheet_files.FIT_TASK and "VAT" not in sheet_files.FIT_TASK


def test_takings_and_costs_do_not_share_one_total(monkeypatch):
    """The takings of four weeks stood as costs above the rent (2026-12-30)."""
    request = "thu chi tháng 1: doanh thu 18 triệu, thuê nhà 12 triệu"
    costs, other = {"template": "chi-phi-hoat-dong"}, {"template": sheet_files.OTHER}
    assert ask(monkeypatch, request, costs, fit(money="both"), other)[0] is None
    assert sheet_templates.one_way(LIBRARY["chi-phi-hoat-dong"], request)
    assert not sheet_templates.one_way(LIBRARY["chi-phi-hoat-dong"], "chi 3 khoản")
    assert not sheet_templates.one_way(LIBRARY["vay-tra-deu"], request)


def test_a_unit_said_once_counts_for_the_whole_list(monkeypatch):
    """Measured 2026-12-28: of "10, 12, 15 và 20 triệu" only the last pay was kept."""
    request = "Bảng lương Excel cho 4 người, lương lần lượt 10, 12, 15 và 20 triệu"
    sheet = LIBRARY["bang-luong"]["sheets"][0]["id"]
    rows = [dict(ten=None, lcb=n * 10**6) for n in (10, 12, 15, 20)]
    answer = dict(title="Bảng lương", unit="", period="", sheets={})
    answer["sheets"][sheet] = {"inputs": {}, "rows": rows, "size": 4}
    template, enough = {"template": "bang-luong"}, fit()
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
    template, enough = {"template": "vay-tra-deu"}, fit()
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
    """The answer about a chart of the guests; no kind, no chart."""
    one = dict(
        type=kind,
        names="Khách mời › Họ và tên",
        values=["Khách mời › Số người đi"],
        **more,
    )
    return dict(wanted=bool(kind), charts=[one] if kind else [])


def test_a_chart_the_user_asks_for_is_drawn_from_the_cells(monkeypatch):
    """Most templates have no chart; asking for one no longer gives up the template."""
    lacks = fit("biểu đồ cột")
    asks = {"facts": [dict(words="biểu đồ cột", label="", stands="asked")]}
    answers = {"template": "khach-moi"}, lacks, guests(), chart()
    built, _ = ask(monkeypatch, GUESTS + ", vẽ biểu đồ cột", *answers, checks=[asks])
    (drawn,) = built[0]["sheets"][0]["charts"]
    assert drawn["type"] == "column" and drawn["titles_from_data"]
    assert drawn["title"] == "Số người đi theo họ và tên"
    assert "Đã vẽ theo yêu cầu: biểu đồ cột" in built[1]["told"]["text"]


def test_a_chart_that_can_not_be_drawn_leaves_the_template(monkeypatch):
    """The ordinary plan can still draw it."""
    lacks = fit("biểu đồ cột")
    answers = {"template": "khach-moi"}, lacks, guests(), dict(wanted=True, charts=[])
    built, _ = ask(monkeypatch, GUESTS + ", vẽ biểu đồ cột", *answers)
    assert built is None


def test_a_template_stays_when_only_the_question_of_its_chart_fails(monkeypatch):
    lacks = fit("biểu đồ cột")
    answers = {"template": "khach-moi"}, lacks, guests(), TimeoutError()
    built, _ = ask(monkeypatch, GUESTS + ", vẽ biểu đồ cột", *answers)
    assert sheet_charts.NO_ANSWER in built[1]["told"]["text"]


def test_no_chart_is_drawn_when_the_user_wants_none(monkeypatch):
    """ "Không cần biểu đồ" names a chart too."""
    lacks = fit()
    answers = {"template": "khach-moi"}, lacks, guests(), chart(None)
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
    answer = dict(wanted=True, charts=[answer])
    values["charts"], _ = sheet_charts.specs(template, held, answer)
    (sheet,) = sheet_templates.workbook(template, values)["sheets"]
    first, last = re.findall(r"\d+", sheet["charts"][0]["data"])
    names = [sheet["rows"][n - 1][0]["value"] for n in range(int(first), int(last) + 1)]
    assert names[0] == "Tiền nhà, trả góp" and names[-1] == "Chi khác"


def startup():
    """The plan of a café: what it costs to open, and every month."""
    template = sheet_templates.library()["ke-hoach-kinh-doanh"]
    costs = [("Mặt bằng", 10), ("Lương", 15), ("Điện nước", 3)]
    goods = [("Bàn ghế", 20), ("Máy pha", 35), ("Biển hiệu", 6)]
    sheets = dict(
        von=dict(inputs={}, rows=[dict(ten=n, gia=a) for n, a in goods], size=3),
        cp=dict(inputs={}, rows=[dict(ten=n, tien=a) for n, a in costs], size=3),
    )
    return template, dict(sheets=sheets)


def test_each_part_gets_its_own_chart_and_no_total():
    """Live 2027-01-02: one chart for two parts, its range over the row “Tổng cộng”."""
    template, values = startup()
    held = sheet_charts.choices(template, values)
    # A part of the third sheet says nothing about the rows of the others.
    part = next(iter(held["parts"]))
    names = "Chi phí tháng › Khoản chi hằng tháng"
    wanted = ["Vốn ban đầu › Thành tiền", "Chi phí tháng › Số tiền"]
    # The name taken from the other table is set right.
    charts = [dict(type="column", names=names, values=[v], part=part) for v in wanted]
    answer = dict(wanted=True, charts=charts)
    values["charts"], _ = sheet_charts.specs(template, held, answer)
    first, second, _ = sheet_templates.workbook(template, values)["sheets"]
    assert [c["data"] for c in first["charts"]] == ["E3:E6"]
    assert [c["data"] for c in second["charts"]] == ["C3:C6"]


def test_a_result_of_results_can_be_drawn():
    """“Tồn cuối kỳ” comes from “Nhập” and “Xuất”, which are formulas themselves."""
    template = sheet_templates.library()["nhap-xuat-ton"]
    goods = dict(ton=[dict(ten="Gạo")], nhap=[dict(ten="Gạo", sl=5)])
    goods["xuat"] = [dict(ten="Gạo", sl=2)]
    sheets = {key: dict(inputs={}, rows=rows) for key, rows in goods.items()}
    held = sheet_charts.choices(template, dict(sheets=sheets))
    assert "Tồn kho › Tồn cuối kỳ" in held["values"]
    assert not any("Giá trị tồn" in label for label in held["values"])


def two_ways(**more):
    template = sheet_templates.library()["tong-hop-hai-chieu"]
    rows = [dict(nhom="Lớp A", sl=25, **more), dict(nhom="Lớp B", sl=30, **more)]
    groups = [dict(nhom="Lớp A"), dict(nhom="Lớp B")]
    sheets = {s["id"]: dict(inputs={}, rows=[]) for s in template["sheets"]}
    sheets["d"]["rows"], sheets["th"]["rows"] = rows, groups
    return template, dict(sheets=sheets)


def test_months_nobody_gave_are_no_figures_of_a_chart():
    """Live 2027-01-02: the bars of "Theo nhóm và tháng" were all 0 for a count alone."""
    template, values = two_ways()
    shown, figures = sheet_charts.filled(template, values)
    assert figures and [c["key"] for c in shown["th"]] == ["stt", "nhom"]
    assert sheet_templates.one_list(template, values)
    assert not sheet_templates.one_list(*two_ways(mon="Toán"))
    cross = template["pivot"]["period"]["month"]
    assert sheet_templates.one_list(*two_ways(**{cross: 1}), "tiền từng phòng")
    assert not sheet_templates.one_list(
        *two_ways(**{cross: 1}), "tiền tháng 1 từng phòng"
    )


def test_marks_the_table_can_not_average_leave_the_template():
    """Live 2027-01-02: two subjects stood as two tests, the average waited for the exams."""
    template = sheet_templates.library()["bang-diem-mon"]
    (sheet,) = template["sheets"]
    marks = [dict(ten="An", x1=8, x2=7), dict(ten="Bình", x1=6, x2=9)]
    values = dict(sheets={sheet["id"]: dict(inputs={}, rows=marks)})
    assert sheet_templates.idle(template, values, "có điểm trung bình", None)
    names = dict(sheets={sheet["id"]: dict(inputs={}, rows=[dict(ten="An")])})
    assert not sheet_templates.idle(template, names, "có điểm trung bình", None)
    # The marks were said, and the table took the names alone.
    assert sheet_templates.idle(
        template, names, "An toán 8 văn 7, có điểm trung bình", None
    )
    for later in (
        "bảng điểm lớp 10A1 học kỳ 1 năm học 2026-2027, có cột trung bình để tôi điền",
        "điểm trung bình, học phí 5 triệu 500, gọi 0912345678 trước ngày 12/1/2027",
        "điểm trung bình, gọi 0912 345 678",
    ):
        assert not sheet_templates.idle(template, names, later, None)
    marks[0] |= dict(gk=8, ck=9)
    assert not sheet_templates.idle(template, values, "có điểm trung bình", None)


@pytest.mark.parametrize(
    ("name", "rows", "request_"),
    [
        ("di-cho", [dict(ten="Gạo", sl=2)], "đi chợ: 2 gạo, tính thành tiền"),
        ("lich-truc", [dict(ten="An")], "lịch trực của An, có thứ"),
    ],
)
def test_a_table_that_waits_for_a_price_stays(name, rows, request_):
    template = sheet_templates.library()[name]
    sheets = {s["id"]: dict(inputs={}, rows=rows) for s in template["sheets"]}
    assert not sheet_templates.idle(template, dict(sheets=sheets), request_, None)


def test_quarters_go_into_no_table_of_months():
    template = sheet_templates.library()["doanh-thu-thang"]
    for request, other in (
        ("doanh thu quý 1 là 420, quý 2 là 515", True),
        ("doanh thu từng tháng của quý 1 và quý 2", False),
        ("kế hoạch quý I", False),
    ):
        assert sheet_templates.in_other_periods(template, request) is other


def test_the_one_chart_of_twelve_months_is_the_chart_asked_for():
    """Live 2027-01-02: the same bars were drawn twice."""
    template = sheet_templates.library()["doanh-thu-thang"]
    (sheet,) = template["sheets"]
    rows = [dict(row=r["id"], dt=5) for r in sheet["rows"]["fixed"][:3]]
    held = sheet_charts.choices(
        template, dict(sheets={sheet["id"]: dict(inputs={}, rows=rows)})
    )
    label = next(v for v in held["values"] if v.endswith("Doanh thu"))
    one = dict(type="line", names=[*held["names"]][0], values=[label])
    drawn, _ = sheet_charts.specs(template, held, dict(charts=[one]))
    shown, added, asked, others = sheet_charts.without_own(template, drawn)
    assert not added and not others and [c["type"] for c in asked] == ["line"]


def sales(monkeypatch, request, *answers):
    """The template with a chart of the income of each product, asked for a chart."""
    template = sheet_templates.library()["doanh-thu-san-pham"]
    (sheet,) = template["sheets"]
    rows = [
        dict(ten=name, sl=count, gia=5) for name, count in (("Sơn", 2), ("Gạch", 3))
    ]
    values = dict(sheets={sheet["id"]: dict(inputs={}, rows=rows)})
    asked, left = [], list(answers)

    async def answer(_, question, schema, now):
        asked.append((question, schema))
        if isinstance(left[0], Exception):
            raise left.pop(0)
        return left.pop(0)

    monkeypatch.setattr(sheet_files, "asked", answer)
    template, added, about = asyncio.run(
        sheet_files.charted(None, template, values, request, None)
    )
    own = [chart for sheet in template["sheets"] for chart in sheet["charts"]]
    return own, added, about, asked


def sold(kind, title):
    template = sheet_templates.library()["doanh-thu-san-pham"]
    (sheet,) = template["sheets"]
    column = next(c for c in sheet["columns"] if c["title"].startswith(title))
    one = dict(type=kind, names="", values=[f"{sheet['name']} › {column['title']}"])
    return dict(wanted=True, charts=[one])


def test_the_chart_of_a_template_is_in_the_kind_asked_for(monkeypatch):
    own, added, about, asked = sales(
        monkeypatch, "có biểu đồ cột", sold("column", "Doanh thu")
    )
    assert [chart["type"] for chart in own] == ["column"] and not added
    assert about["asked"] == own and not about["others"] and not about["missing"]


def test_a_chart_of_another_column_is_added_and_told_apart(monkeypatch):
    """The chart of the income was told as the one of the counts that was asked for."""
    own, added, about, _ = sales(
        monkeypatch, "có biểu đồ cột số lượng", sold("column", "Số lượng")
    )
    ((chart,),) = added.values()
    assert about["asked"] == [chart] and about["others"] == own and len(own) == 1


def test_the_chart_of_a_template_goes_when_the_user_wants_none(monkeypatch):
    request = "không cần biểu đồ cột đâu"
    own, added, about, _ = sales(monkeypatch, request, dict(wanted=False, charts=[]))
    assert not own and not added and not about


def test_ten_reams_are_counted_and_a_pack_keeps_its_name():
    """Ten reams at 70.000 came to 70.000 (live 2027-01-02)."""
    (sheet,) = sheet_templates.library()["di-cho"]["sheets"]
    request = "giấy A4 10 ram giá 70.000, sữa thùng 48 hộp giá 350.000"
    ream = dict(ten="Giấy A4 10 ram", sl=1, dvt="ram", gia=70000)
    pack = dict(ten="Sữa thùng 48 hộp", sl=1, dvt="thùng", gia=350000)
    sheet_templates.count_from_name(sheet, ream, request)
    sheet_templates.count_from_name(sheet, pack, request)
    assert (ream["ten"], ream["sl"]) == ("Giấy A4", 10)
    assert (pack["ten"], pack["sl"]) == ("Sữa thùng 48 hộp", 1)
    rice = dict(ten="Gạo ST25 10 kg", sl=1, dvt="kg", gia=250000)
    sheet_templates.count_from_name(sheet, rice, "gạo ST25 10 kg giá 250.000")
    assert (rice["ten"], rice["sl"]) == ("Gạo ST25 10 kg", 1)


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
        answer = dict(wanted=True, charts=[answer])
        charts, _ = sheet_charts.specs(template, held, answer)
        if held["values"][label] != held["names"][names]:
            assert charts, template["id"]
        built(template, {"charts": charts})


def test_a_guest_is_no_part_of_the_name_of_the_event(monkeypatch):
    """ "Đám cưới: gia đình chú Tám 5 người" names a wedding, then its first guest."""
    lacks = fit()
    filled = guests("Đám cưới gia đình chú Tám")
    built, _ = ask(monkeypatch, GUESTS, {"template": "khach-moi"}, lacks, filled)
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


@pytest.mark.parametrize(
    "ask, wrote, right",
    [
        ("theo dõi chi tiêu tháng 1", "Tháng 1 năm 2026", "Tháng 1 năm 2027"),
        ("ngân sách quý 1", "Quý 1 năm 2026", "Quý 1 năm 2027"),
        ("ngân sách quý I", "Quý I năm 2026", "Quý I năm 2027"),
        ("ngân sách quý 1", "Quý I năm 2026", "Quý I năm 2027"),
        ("ngân sách quý II", "Quý 1 năm 2027", None),
        ("bảng lương tháng 12", "Tháng 12 năm 2026", "Tháng 12 năm 2026"),
        ("bảng lương tháng 11", "Tháng 11 năm 2026", "Tháng 11 năm 2026"),
        ("báo cáo doanh thu tháng 1", "Tháng 1 năm 2026", "Tháng 1 năm 2026"),
        ("chi tiêu tháng 1/2026", "Tháng 1 năm 2026", "Tháng 1 năm 2026"),
    ],
)
def test_a_month_without_a_year_is_the_coming_one(ask, wrote, right):
    """On 30/12/2026 a budget for "tháng 1" was made for January 2026."""
    rules = sheet_templates.Cleaner(ask, amounts(ask), date(2026, 12, 30))
    assert rules.period(wrote) == right


@pytest.mark.parametrize(
    "ask, months",
    [
        ("kế hoạch doanh thu quý I", [1, 2, 3]),
        ("doanh thu quý 2 và quý 3", [4, 5, 6, 7, 8, 9]),
        ("doanh thu quý 1 đến 3", list(range(1, 10))),
        ("tiền điện nước 6 tháng cuối năm", [7, 8, 9, 10, 11, 12]),
        ("doanh thu cả năm", list(range(1, 13))),
        ("doanh thu tháng 5, so với quý 1", list(range(1, 13))),
        ("thu chi quỹ 3 lớp", list(range(1, 13))),
    ],
)
def test_a_quarter_gets_its_own_months(ask, months):
    """A plan for "quý I" had the rows of the twelve months (2026-12-30)."""
    found = 0
    for whole in sheet_templates.library().values():
        for sheet in sheet_templates.for_months(whole, ask)["sheets"]:
            cells = [row.get("cells", {}) for row in sheet["rows"].get("fixed", ())]
            names = [cell.get("thang") for cell in cells]
            if names and all(names):
                found += 1
                assert names == [f"Tháng {month}" for month in months]
    assert found == 5
    sheet_templates.check_template(sheet_templates.for_months(whole, ask), "one")


def test_a_payroll_holds_the_rate_it_is_made_of():
    """A payroll said that it left out "3 người" and "trừ bảo hiểm 10,5%" (2026-12-30)."""
    template = sheet_templates.library()["bang-luong-bao-hiem-thue"]
    sheet = template["sheets"][0]["id"]
    values = dict(
        title="Bảng lương",
        unit="",
        period="",
        left=[],
        sheets={
            sheet: dict(inputs={}, rows=[dict(ten=n) for n in ("An", "Bình", "Chi")])
        },
    )
    asked = ["3 người", "trừ bảo hiểm 10,5%", "4 người", "trừ bảo hiểm 12%"]
    assert sheet_templates.truly_missing(template, values, asked) == asked[2:]
    said = "tính lương 3 người, trừ bảo hiểm 10,5%"
    assert sheet_templates.lost_measures(template, values, said) == []


@pytest.mark.parametrize(
    "ask, first, monthly",
    [
        ("tiết kiệm mỗi tháng 5 triệu trong 12 tháng lãi 6% một năm", None, 5000000),
        ("gửi ban đầu 5 triệu, mỗi tháng thêm 5 triệu, 12 tháng", 5000000, 5000000),
    ],
)
def test_an_amount_said_once_fills_one_input(ask, first, monthly):
    """12 deposits of 5 million came to 65 million (2026-12-30)."""
    (sheet,) = [
        sheet
        for one in sheet_templates.library().values()
        for sheet in one["sheets"]
        if {"Số tiền gửi ban đầu", "Gửi thêm mỗi tháng"}
        <= {item["label"] for item in sheet.get("inputs", ())}
    ]
    keys = {item["label"]: item["key"] for item in sheet["inputs"]}
    start, more = keys["Số tiền gửi ban đầu"], keys["Gửi thêm mỗi tháng"]
    inputs = {start: 5000000, more: 5000000}
    sheet_templates.without_twice(inputs, sheet, ask)
    assert (inputs[start], inputs[more]) == (first, monthly)


def test_a_column_the_template_has_is_not_missing():
    """The guest list was made without its template over two columns it has (2026-12-30)."""
    template = sheet_templates.library()["khach-moi"]
    for phrase in ("cột số người", "tiền mừng"):
        assert sheet_templates.has_place(template, phrase)
    for phrase in ("cột bảo hành", "số", "VAT 8%"):
        assert not sheet_templates.has_place(template, phrase)


def test_a_comparison_with_one_side_is_no_comparison():
    """Three internet plans were all goods of the first supplier (2026-12-30)."""
    template = sheet_templates.library()["so-sanh-nha-cung-cap"]
    (sheet,) = template["sheets"]

    def values(*rows):
        return {"sheets": {sheet["id"]: {"inputs": {}, "rows": list(rows)}}}

    assert sheet_templates.one_sided(template, values(dict(g1=165000), dict(g1=185000)))
    assert not sheet_templates.one_sided(template, values(dict(g1=165000, g2=185000)))
    assert not sheet_templates.one_sided(template, values({}))


def test_two_periods_with_the_same_amounts_compare_nothing():
    """The plans stood as "Kỳ trước" and as "Kỳ này", 0% everywhere (2026-12-30)."""
    (template,) = [
        one
        for one in sheet_templates.library().values()
        if one["name"] == "Bảng so sánh hai kỳ"
    ]
    (sheet,) = template["sheets"]
    before, now = [
        column["key"]
        for column in sheet_templates.asked_columns(sheet)
        if column.get("kind") in ("money", "number")
    ][:2]

    def compared(*rows):
        rows = [{before: one, now: two} for one, two in rows]
        values = {"sheets": {sheet["id"]: {"inputs": {}, "rows": rows}}}
        return sheet_templates.one_sided(template, values)

    assert compared((165000, 165000), (185000, 185000))
    assert not compared((165000, 165000), (185000, 190000))
    assert not compared((165000, None), (185000, None))
    assert not compared((165000, 165000))


def test_a_whole_amount_is_shared_before_anybody_paid():
    """1.2 million for five friends came to 0 each: the template had no place for it."""
    rows = [dict(ten=name) for name in ("An", "Bình", "Chi", "Dũng", "Em")]
    told = told_results("chia-tien-nhom", dict(tong=1200000), rows)
    assert told["An, phần phải chịu"] == told["Em, phải đóng thêm"] == "240.000 đồng"
    rows[0]["da"] = 1200000
    told = told_results("chia-tien-nhom", dict(tong=1200000), rows)
    assert told["An, được nhận lại"] == "960.000 đồng"


def test_counts_that_stand_nowhere_are_found():
    """Five goods with their numbers in stock were all "Hết hàng" (2026-12-30)."""
    template = LIBRARY["nhap-xuat-ton"]
    request = (
        "kho 2 mặt hàng: bút 200 cái giá 4 nghìn, vở 150 quyển giá 9 nghìn, quý 12"
    )
    rows = [
        dict(ma="", ten="Bút", dvt="cái", dau=None, gia=4000, min=None),
        dict(ma="", ten="Vở", dvt="quyển", dau=None, gia=9000, min=None),
    ]
    empty = {"inputs": {}, "rows": []}
    values = dict(
        title="Kho",
        left=[],
        sheets={sheet["id"]: empty for sheet in template["sheets"]}
        | {"ton": {"inputs": {}, "rows": rows}},
    )
    lost = sheet_templates.lost_counts(values, request)
    assert lost == ["200 cái", "150 quyển"]
    assert sheet_files.unfit(template, (values, [], [], [], [], [], lost))
    rows[0]["dau"], rows[1]["dau"] = 200, 150
    assert sheet_templates.lost_counts(values, request) == []


def test_what_stands_in_the_cells_is_no_remark():
    values = dict(
        title="",
        left=["phòng 1 dùng 85 số điện 6 khối nước", "toán và văn hệ số 2"],
        sheets={"p": {"inputs": {}, "rows": [dict(ten="Phòng 1", dien=85, nuoc=6)]}},
    )
    assert sheet_templates.without_held(values, values["left"]) == [
        "toán và văn hệ số 2"
    ]


def test_what_a_template_is_named_for_is_not_missing():
    loan_table = LIBRARY["vay-tra-deu"]
    assert sheet_templates.has_place(loan_table, "trả đều hằng tháng")
    assert not sheet_templates.has_place(loan_table, "phí trả trước hạn")


def test_an_even_saving_says_how_many_months_it_takes():
    """Three million a month became a second thing to save for (2026-12-30)."""
    told = told_results(
        "muc-tieu-tiet-kiem", rows=[dict(ten="Laptop", can=25e6, co=4e6, du=3e6)]
    )
    assert told["Laptop, số tháng để đủ"] == "7"


@pytest.mark.parametrize("weights, mean", [({}, "8"), (dict(h1=2, h2=2), "7,8")])
def test_marks_are_weighed_only_when_the_user_says_so(weights, mean):
    told = told_results("tong-ket-lop", weights, [dict(ten="Hà", toan=8, van=7, anh=9)])
    assert told["Hà, trung bình"] == mean


def shown_columns(key, inputs, rows, *columns):
    """The shown cells of the named columns of the first sheet, for each row given."""
    template = LIBRARY[key]
    values = {"title": "", "unit": "", "period": "", "left": [], "sheets": {}}
    for sheet in template["sheets"]:
        given = rows if sheet is template["sheets"][0] else ()
        empty = {one["key"]: None for one in sheet_templates.asked_columns(sheet)}
        part = dict(inputs={}, rows=[empty | row for row in given], size=None)
        sheet_templates.number_rows(sheet, part["rows"], None, "")
        values["sheets"][sheet["id"]] = part
    values["sheets"][template["sheets"][0]["id"]]["inputs"] = inputs
    page = sheet_templates.Page(template["sheets"][0], values)
    workbook = sheet_templates.workbook(template, values)
    found = sheet_templates.Results(workbook, TODAY)
    at = [[one["key"] for one in page.columns].index(key) + 1 for key in columns]
    return [
        [found.shown(page.sheet["name"], page.first + row, column) for column in at]
        for row in range(len(rows))
    ]


def test_goods_below_the_common_limit_are_reported():
    rows = [
        dict(ten="Bút", dau=200),
        dict(ten="Vở", dau=80),
        dict(ten="Thước", dau=90, min=50),
    ]
    shown = shown_columns("nhap-xuat-ton", dict(min=100), rows, "bao")
    assert shown == [["Đủ hàng"], ["Sắp hết"], ["Đủ hàng"]]


def test_a_task_without_a_day_starts_after_the_one_above():
    rows = [
        dict(viec="Phá dỡ", bd="05/01/2027", so=5),
        dict(viec="Điện nước", so=7),
        dict(viec="Sơn", so=6),
    ]
    start = dict(ngay="05/01/2027")
    shown = shown_columns("tien-do-thi-cong", start, rows, "tu", "kt")
    first = (date(2027, 1, 5) - date(1899, 12, 30)).days
    assert shown == [[first + a, first + b] for a, b in ((0, 4), (5, 11), (12, 17))]


def test_a_number_that_grows_evenly():
    inputs = dict(gi="Chạy bộ", dv="km", loai="Tuần", dau=10, r=0.1, n=8)
    told = told_results("ke-hoach-tang-deu", inputs, size=8)
    assert told["Tổng cộng, kế hoạch"] == "114,37"


def test_the_cost_of_buying_and_using_is_compared():
    rows = [
        dict(ten="Xe điện", gia=32e6, dung=900, don=120),
        dict(ten="Xe xăng", gia=28e6, dung=900, don=480),
    ]
    told = told_results("so-sanh-chi-phi-su-dung", dict(nam=3), rows)
    assert told["Xe điện, tổng chi phí"] == "35.888.000 đồng"
    assert told["Xe xăng, tổng chi phí"] == "43.552.000 đồng"


def test_one_asset_is_written_off_year_by_year():
    told = told_results("khau-hao-theo-nam", dict(ten="Máy pha", gia=48e6, nam=4))
    assert told["Tổng cộng, khấu hao trong năm"] == "48.000.000 đồng"
    assert told["Khấu hao một tháng"] == "1.000.000 đồng"


def test_a_cost_that_is_a_share_of_the_takings():
    """A month of rent stood in each of four weeks (2026-12-30)."""
    rows = [
        dict(nd=f"Tuần {n}", loai="Thu", so=so) for n, so in enumerate((18e6, 21e6), 1)
    ]
    rows += [
        dict(nd="Nguyên liệu", loai="Chi", pt=0.35),
        dict(nd="Nhà", loai="Chi", so=12e6),
    ]
    told = told_results("lai-lo-cua-hang", rows=rows)
    assert told["Tổng chi"] == "25.650.000 đồng"
    assert told["Lãi (số âm là lỗ)"] == "13.350.000 đồng"


def test_a_list_of_amounts_and_the_file_itself_are_no_needs():
    listed = "doanh thu tuần 1 là 18 triệu, tuần 2 21 triệu"
    assert sheet_templates.is_listed(listed)
    assert sheet_templates.is_listed("excel lịch chạy bộ 8 tuần")
    assert sheet_templates.is_listed("được bao nhiêu")
    assert sheet_templates.is_listed("cái nào rẻ hơn")
    trip = "kế hoạch đi Huế 3 ngày"
    assert sheet_templates.is_listed(trip, f"{trip} từ 10/1 có chi phí từng ngày")
    for need in (
        "mỗi tuần tăng 10%",
        "bao nhiêu tháng thì đủ",
        "theo từng tháng",
        "tính ngày kết thúc",
    ):
        assert not sheet_templates.is_listed(need)
    share = "chi nguyên liệu bằng 35% doanh thu"
    assert sheet_templates.has_rate(LIBRARY["lai-lo-cua-hang"], share)
    assert not sheet_templates.has_rate(LIBRARY["chi-phi-hoat-dong"], share)


def test_costs_are_shared_by_the_rates_the_user_gives():
    rows = [dict(ten="An", pt=0.4), dict(ten="Bình", pt=0.35), dict(ten="Chi")]
    told = told_results("chia-tien-nhom", dict(tong=9e6), rows)
    shares = [told[f"{name}, phần phải chịu"] for name in ("An", "Bình", "Chi")]
    assert shares == ["3.600.000 đồng", "3.150.000 đồng", "2.250.000 đồng"]
    assert sheet_templates.has_place(LIBRARY["tong-ket-lop"], "toán và văn hệ số 2")
    assert not sheet_templates.is_listed("An chịu 40%, Bình 35%, Chi 25%")


def test_a_price_times_a_count_in_one_row_is_not_paid_twice():
    said = "xe điện 32 triệu, mỗi tháng đi 900 km, xe điện tốn 120 đồng một km"
    row = dict(ten="Xe điện", gia=32e6, dung=900, don=120, khac=108000)
    sheet_templates.without_own_product(row, said)
    assert row["khac"] is None and row["don"] == 120
    held = dict(sheets=dict(tk=dict(inputs=dict(r=0.06), rows=[])))
    assert sheet_templates.without_held(held, ["lãi 0,5% một tháng", "lãi 7%"]) == [
        "lãi 7%"
    ]


def test_the_one_who_paid_the_bill_gets_the_others_shares_back():
    rows = [dict(ten="An", pt=0.4), dict(ten="Bình", pt=0.35), dict(ten="Chi", pt=0.25)]
    told = told_results("chia-tien-nhom", dict(tong=9e6, nguoi="An"), rows)
    assert told["An, được nhận lại"] == "5.400.000 đồng"
    assert told["Bình, phải đóng thêm"] == "3.150.000 đồng"


def test_lessons_missed_come_off_the_fee():
    rows = [dict(ten="Mai", da=1e6), dict(ten="Tú")]
    told = told_results("diem-danh-hoc-phi", dict(phi=1.5e6, tru=5e4), rows)
    assert told["Mai, còn thiếu"] == "500.000 đồng"
    assert told["Tú, học phí phải thu"] == "1.500.000 đồng"


def test_a_commission_is_added_to_the_fixed_wage():
    rows = [
        dict(ten="Lan", lcb=6e6, ds=12e7),
        dict(ten="Tú", lcb=5e6, ds=1e8, rieng=0.03),
    ]
    told = told_results("luong-ban-hang", dict(hh=0.02), rows)
    assert told["Lan, thực lĩnh"] == "8.400.000 đồng"
    assert told["Tú, thực lĩnh"] == "8.000.000 đồng"


def test_the_wish_for_the_file_is_not_answered_as_a_question(monkeypatch):
    """The answer of a file just made said that no file can be made (measured 2026-12-31)."""
    said = "làm cho tôi một file excel khách mời đám cưới"
    asks = {"facts": [dict(words=said, label="", stands="asked")]}
    answers = {"template": "khach-moi"}, fit(), guests()
    built, _ = ask(monkeypatch, said, *answers, checks=[asks])
    assert built is not None and "không thể" not in built[1]["told"]["text"]
    told = built[1]["told"]["text"]
    assert told.startswith(("- ", "Đã"))


def test_the_file_name_has_the_year_of_the_sheet():
    """On 31 December a budget for January was named after the year that ends."""
    from src.application.services.sheet_templates import with_year_of

    title, period = "Ngân sách tháng 1 năm 2026", "Tháng 1 năm 2027"
    assert with_year_of(title, period, {"thang", "1"}) == "Ngân sách tháng 1 năm 2027"
    assert with_year_of(title, period, {"thang", "2026"}) == title
    assert with_year_of(title, "", set()) == title
    assert with_year_of("Ngân sách tháng 1", period, set()) == "Ngân sách tháng 1"


def test_words_that_name_nothing_are_no_missing_part():
    """ "12 cho" and "mỗi ngày" were told as parts the file has no place for (2026-12-31)."""
    from apps.harness.sheet_files import only_a_link

    fields = {"columns": [{"key": "ngay", "title": "Ngày", "kind": "date"}]}
    template = {"sheets": [fields]}
    assert only_a_link(template, "12 cho") and only_a_link(template, "mỗi ngày")
    for words in ("trong 5 năm", "phí hồ sơ", "mỗi tuần", "ngày"):
        assert not only_a_link(template, words)


def test_three_products_are_no_twelve_months():
    """The sums of three products filled a year, each of them four times (2027-01-02)."""
    template = sheet_templates.library()["tong-quan-kinh-doanh"]
    first = template["sheets"][0]

    def cycled(*sales):
        sheets = {s["id"]: {"inputs": {}, "rows": []} for s in template["sheets"]}
        sheets[first["id"]]["rows"] = [{"dt": one} for one in sales]
        return sheet_templates.cycled(template, {"sheets": sheets})

    assert cycled(*[36, 112, 92] * 4)
    # One amount for every month, two halves of a year, a short table, figures of their own.
    assert not cycled(*[10] * 12)
    assert not cycled(*[10] * 6, *[12] * 6)
    assert not cycled(36, 112, 92)
    assert not cycled(*range(12))
    assert not cycled()


def test_a_request_without_figures_is_read_with_the_reply_before_it():
    reply = {"role": "assistant", "content": "x" * 3000 + "Cà phê: 112.200.467"}
    call = SimpleNamespace(messages=[reply, {"role": "user", "content": "…"}])
    told = sheet_files.told_before(call, "Làm Excel tổng hợp từ kết quả đó")
    assert told.endswith("Cà phê: 112.200.467")
    assert len(told) == sheet_files.BEFORE_CHARS
    assert sheet_files.told_before(call, "Làm Excel chi 5 triệu") == ""
    assert sheet_files.told_before(SimpleNamespace(messages=[]), "Làm Excel") == ""


@pytest.mark.asyncio
async def test_the_picker_is_told_the_reply_before(monkeypatch):
    seen = []

    async def asked(inference, question, schema, now):
        seen.append(question)
        return {"template": sheet_files.OTHER}

    monkeypatch.setattr(sheet_files, "asked", asked)
    await sheet_files.picked(None, LIBRARY, "tổng hợp", None, before="Cà phê: 112")
    await sheet_files.picked(None, LIBRARY, "tổng hợp", None)
    assert "“Cà phê: 112”" in seen[0] and "last reply" not in seen[1]


def test_the_sales_of_a_product_are_not_its_cost():
    """Sales stood under "Giá vốn", and the total of the answer was a row (2027-01-02)."""
    template = LIBRARY["doanh-thu-san-pham"]
    (sheet,) = template["sheets"]
    columns = sheet_templates.asked_columns(sheet)
    rows = [
        dict(ten="Cà phê", sl=935, gia=120000.5, von=112200467.5),
        dict(ten="Nước mắm", sl=1124, gia=82000.5, von=60000),
        dict(ten=None, sl=2059, gia=None, von=112260467.5),
    ]
    kept = sheet_templates.without_sum_row(rows, columns)
    assert kept == rows[:2]
    for label, left in (("Tổng cộng", 2), ("TỔNG", 2), ("Tổng hợp", 3)):
        named = [*rows[:2], {**rows[2], "ten": label}]
        assert len(sheet_templates.without_sum_row(named, columns)) == left
    # The sales of all stood under the price of one (live 2027-01-02).
    total = dict(ten="Tổng", sl=2059, gia=240721541.5)
    assert sheet_templates.without_sum_row([*rows[:2], total], columns) == rows[:2]
    copied = [dict(ten=n, sl=2, gia=p, von=p) for n, p in (("A", 500), ("B", 700))]
    sheet_templates.without_results(copied, sheet)
    assert [row["von"] for row in copied] == [None, None]
    sheet_templates.without_results(kept, sheet)
    assert [row["von"] for row in kept] == [None, 60000]
    # A kind chosen from a list is a name too.
    chosen = [
        dict(key="viec", kind="choice"),
        dict(key="noi"),
        dict(key="tien", kind="money"),
    ]
    spent = [
        dict(viec="Đổ xăng", noi="Petrolimex", tien=1e5),
        dict(viec="Thay dầu", noi="Minh", tien=1.5e5),
        dict(viec="Sửa chữa", noi=None, tien=2.5e5),
    ]
    assert sheet_templates.without_sum_row(spent, chosen) == spent
    # One piece at its price: the same amount in two cells may be meant.
    one = [dict(ten="Tủ", sl=1, gia=5e6, von=5e6)]
    sheet_templates.without_results(one, sheet)
    assert one[0]["von"] == 5e6
    # Goods paid in full: "đã trả" is the same amount and stays (review 2027-01-02).
    goods = LIBRARY["theo-doi-vat-tu"]["sheets"][0]
    paid = [{column["key"]: None for column in goods["columns"]}]
    count, price = re.fullmatch(
        r"\{(\w+)\}\*\{(\w+)\}",
        next(c["formula"] for c in goods["columns"] if "}*{" in c.get("formula", "")),
    ).groups()
    paid[0].update({count: 50, price: 90000, "tra": 4500000})
    sheet_templates.without_results(paid, goods)
    assert paid[0]["tra"] == 4500000


def test_only_a_nameless_row_that_adds_up_is_a_total():
    columns = sheet_templates.asked_columns(LIBRARY["doanh-thu-san-pham"]["sheets"][0])
    rows = [dict(ten="A", sl=2), dict(ten="B", sl=3)]
    for last in (dict(ten="C", sl=5), dict(ten=None, sl=4), dict(ten=None, sl=None)):
        assert sheet_templates.without_sum_row([*rows, last], columns)[-1] == last
    unnamed = [dict(ten=None, sl=2), dict(ten=None, sl=3), dict(ten=None, sl=5)]
    assert sheet_templates.without_sum_row(unnamed, columns) == unnamed
    assert sheet_templates.without_sum_row(rows, columns) == rows


def test_a_week_that_repeats_is_a_week():
    template = LIBRARY["lich-cong-tac-tuan"]
    sheets = {s["id"]: {"inputs": {}, "rows": []} for s in template["sheets"]}
    for sheet in template["sheets"]:
        keys = [column["key"] for column in sheet_templates.asked_columns(sheet)]
        sheets[sheet["id"]]["rows"] = [
            dict.fromkeys(keys, text) for text in ["Họp giao ban", "Đi cơ sở"] * 6
        ]
    for sheet in template["sheets"]:
        for column in sheet_templates.asked_columns(sheet):
            assert column.get("kind") not in ("money", "number")
    assert not sheet_templates.cycled(template, {"sheets": sheets})


SALES = "Cà phê 112.200.467,50; Nước mắm 92.168.562,00; Gạo ST25 36.352.512,00"


@pytest.mark.parametrize(
    ("rows", "left_out"),
    [
        ([("Cà phê", 1, None), ("Nước mắm", 1, None), ("Gạo ST25", 1, None)], True),
        (
            [
                ("Cà phê", 935, 120000.5),
                ("Nước mắm", 1124, 82000.5),
                ("Gạo ST25", 1024, 35500.5),
            ],
            False,
        ),
    ],
)
def test_a_table_without_the_amounts_of_the_reply_is_refused(rows, left_out):
    """It held a count of 1 for each product and no sales at all (live 2027-01-02)."""
    template = LIBRARY["doanh-thu-san-pham"]
    (sheet,) = template["sheets"]
    values = dict(
        title="T",
        unit="",
        period="",
        left=[],
        sheets={
            sheet["id"]: dict(
                inputs={},
                rows=[dict(ten=ten, sl=sl, gia=gia) for ten, sl, gia in rows],
                size=None,
            )
        },
    )
    today = date(2027, 1, 2)
    assert sheet_files.reply_left_out(template, values, SALES, today) is left_out
    assert not sheet_files.reply_left_out(template, values, "", today)


def test_the_answer_does_not_send_the_user_to_make_the_file():
    told = "Bạn cần tự tạo một tệp Excel mới với 3 dòng. Tổng là 1.650.000 đồng."
    assert sheet_files.to_the_point(told) == "Tổng là 1.650.000 đồng."


def test_a_result_is_no_row_of_a_diary():
    columns = [
        dict(key="ten", title="Việc"),
        dict(key="chi", title="Chi", kind="money"),
    ]
    template = dict(sheets=[dict(id="d", columns=columns)])

    def held(**row):
        return dict(
            sheets=dict(d=dict(inputs={}, rows=[dict(ten="Bán gà", sl=500), row]))
        )

    assert sheet_templates.result_rows(template, held(ten="Lợi nhuận"))
    assert sheet_templates.result_rows(template, held(ten="Tổng chi phí", sl=5))
    assert not sheet_templates.result_rows(template, held(ten="Tổng duyệt"))
    assert not sheet_templates.result_rows(template, held(ten="Tổng công ty Điện lực"))


def test_days_do_not_stand_under_hours():
    template = sheet_templates.library()["bang-luong-theo-gio"]
    (sheet,) = template["sheets"]
    hours = next(c["key"] for c in sheet["columns"] if c["title"] == "Số giờ thường")
    values = dict(sheets={sheet["id"]: dict(inputs={}, rows=[{hours: 26}])})
    for request, other in (
        ("Hoa lương ngày 300 nghìn làm 26 ngày", True),
        ("Hoa làm 26 giờ trong 5 ngày", False),
        ("thêm cột ngày cho bảng trên", False),
    ):
        assert sheet_templates.in_hours(template, values, request) is other


def test_a_pie_of_one_column_leaves_the_chart_of_two():
    own = dict(type="column", title="Cả hai", names="ten", values=["ns", "tc"])
    template = dict(sheets=[dict(id="s", charts=[own])])
    pie = dict(type="pie", title="Thực chi", names="ten", values=["tc"])
    shown, added, asked, others = sheet_charts.without_own(template, {"s": [pie]})
    assert added == {"s": [pie]} and asked == [pie] and others == [own]


def test_a_chart_without_a_subject_shows_what_the_template_shows():
    own = dict(type="bar", title="Doanh thu", names="ten", values=["dt"])
    template = dict(sheets=[dict(id="s", charts=[own])])
    drawn = {
        "s": [dict(type="column", title="Cả ba", names="ten", values=["sl", "gia"])]
    }
    for request, same in (
        ("có dòng tổng và biểu đồ cột.", True),
        ("vẽ biểu đồ cột số lượng", False),
        ("vẽ biểu đồ cột so sánh ba số đó", False),
    ):
        found = sheet_charts.own_first(template, drawn, request)
        assert (found["s"][0]["values"] == ["dt"]) is same
        assert found["s"][0]["type"] == "column"


def test_sales_are_not_a_cost_of_the_diary():
    """500 chickens sold became a loss of 60 million (live 2027-01-02)."""
    template = LIBRARY["nong-nghiep"]
    sold = "500 con gà, giá bán 120.000 đồng/con, thức ăn 30 triệu. Tính doanh thu, lợi nhuận"

    def held(**more):
        rows = [dict(viec="Bán gà", sl=500, gia=120000), dict(vt="Thức ăn", khac=3e7)]
        parts = {sheet["id"]: dict(inputs={}, rows=[]) for sheet in template["sheets"]}
        parts["nn"]["rows"] = [{**rows[0], **more}, rows[1]]
        return dict(sheets=parts)

    assert sheet_templates.sales_as_costs(template, held(), sold)
    assert not sheet_templates.sales_as_costs(template, held(thu=6e7), sold)
    for only_costs in (
        "nhật ký nuôi gà: thức ăn 30 triệu",
        "sổ thu chi: chi điện 2 triệu",
    ):
        assert not sheet_templates.sales_as_costs(template, held(), only_costs)
    # Another column for the sales, or none at all: nothing to object to.
    shop = LIBRARY["doanh-thu-san-pham"]
    goods = dict(
        sheets={shop["sheets"][0]["id"]: dict(inputs={}, rows=[dict(sl=5, gia=9)])}
    )
    assert not sheet_templates.sales_as_costs(shop, goods, sold)


def test_the_reply_says_nothing_of_charts_the_app_draws():
    told = "Quỹ còn 2.900.000 đồng. Để vẽ biểu đồ, bạn cần tự tạo biểu đồ từ 7.500.000 đồng."
    assert sheet_files.to_the_point(told) == "Quỹ còn 2.900.000 đồng."


def test_a_file_from_the_last_reply_is_known():
    from types import SimpleNamespace

    from apps.harness import document_tools

    table = "| Cà phê | 112.200.467 | 95 |\n| Nước mắm | 92.168.562 | 102 |"
    for words, reply, found in (
        ("Làm tệp Excel tổng hợp từ kết quả đó", table, True),
        ("Làm tệp Excel từ tệp bán hàng", table, False),
        ("Làm tệp Excel tổng hợp từ kết quả đó", "Xin chào", False),
    ):
        messages = [
            dict(role="assistant", content=reply),
            dict(role="user", content=words),
        ]
        call = SimpleNamespace(messages=messages, owner_text=words, arguments={})
        assert document_tools.from_reply(call) is found


def test_profit_is_a_line_where_two_periods_are_compared():
    template = LIBRARY["so-sanh-tang-truong"]
    rows = [dict(ten=name, a=5, b=6) for name in ("Doanh thu", "Chi phí", "Lợi nhuận")]
    values = dict(sheets={"ss": dict(inputs={}, rows=rows)})
    assert not sheet_templates.result_rows(template, values)


def test_the_assistant_addressed_as_ban_sells_nothing():
    template = LIBRARY["thu-chi"]
    rows = [dict(nd="Điện", chi=5e5)]
    values = dict(
        sheets={s["id"]: dict(inputs={}, rows=rows) for s in template["sheets"]}
    )
    asked = "Bạn lập giúp mình sổ thu chi: chi điện 500k, xem còn lại bao nhiêu"
    assert not sheet_templates.sales_as_costs(template, values, asked)
    assert sheet_templates.sales_as_costs(template, values, "bán 5 con gà, tính lãi")


def test_an_empty_form_of_two_quarters_keeps_its_months():
    template = LIBRARY["doanh-thu-thang"]
    for request, other in (
        ("kế hoạch bán hàng quý 3 và quý 4 năm 2027", False),
        ("doanh thu quý 1 là 420, quý 2 là 515", True),
    ):
        assert sheet_templates.in_other_periods(template, request) is other


def test_figures_named_before_the_chart_are_drawn():
    own = dict(type="column", title="Cả hai", names="ten", values=["ns", "tc"])
    template = dict(sheets=[dict(id="s", charts=[own])])
    left = {"s": [dict(type="column", title="Còn lại", names="ten", values=["cl"])]}
    for request in (
        "vẽ số còn lại của từng khoản bằng biểu đồ cột",
        "thể hiện số còn lại trên biểu đồ cột",
    ):
        assert sheet_charts.own_first(template, left, request) == left
    pie = {"s": [dict(type="pie", title="Chi", names="ten", values=["tc"])]}
    assert sheet_charts.own_first(template, pie, "có biểu đồ tròn") == pie


def test_a_column_with_another_title_stays_in_the_chart():
    columns = ["Lương › Lương tháng", "Lương › Phụ cấp", "Lương › Thực lĩnh"]
    answer = dict(charts=[dict(values=columns)])
    asked = "biểu đồ cột lương cơ bản, phụ cấp và thực lĩnh"
    assert sheet_charts.as_told(answer, asked)["charts"][0]["values"] == columns
    only = sheet_charts.as_told(answer, "biểu đồ cột thực lĩnh")["charts"][0]
    assert only["values"] == columns[2:]


def test_products_are_no_months():
    """Three products stood under January, February and March (live 2027-01-02)."""
    template = LIBRARY["doanh-thu-thang"]
    (sheet,) = [s for s in template["sheets"] if s["id"] == "dt"]
    first = [row["id"] for row in sheet["rows"]["fixed"]][:2]
    values = dict(
        sheets={
            s["id"]: dict(inputs={}, rows=[dict(row=one, dt=5e6) for one in first])
            if s is sheet
            else dict(inputs={}, rows=[])
            for s in template["sheets"]
        }
    )
    for said, wrong in (
        ("tệp tổng hợp từ kết quả đó\n| Cà phê | 5.000.000 |", True),
        ("doanh thu ba tháng đầu: 5 triệu, 5 triệu", False),
    ):
        assert sheet_templates.months_made_up(template, values, said) is wrong
    values["sheets"]["dt"]["rows"] = []
    assert not sheet_templates.months_made_up(template, values, "bảng doanh thu")


def test_the_wage_of_a_day_is_no_wage_of_a_month():
    for name, wrong in (("bang-luong", True), ("luong-cong-nhat", False)):
        template = LIBRARY[name]
        money = {"bang-luong": "lcb", "luong-cong-nhat": "gia"}[name]
        values = dict(sheets={s["id"]: dict(rows=[]) for s in template["sheets"]})
        values["sheets"]["bl"]["rows"] = [{money: 300_000}]
        check = sheet_templates.wages_of_a_day
        assert check(template, values, "Hoa lương ngày 300 nghìn làm 26 ngày") is wrong
        assert not check(template, values, "Hoa lương 9 triệu, làm 26 ngày")
        assert not check(template, values, "lương theo ngày công, Hoa 9 triệu")
        assert not check(template, values, "lương 9 triệu, phụ cấp 30k/ngày")
        assert check(template, values, "lương Hoa 300k/ngày, 26 công") is wrong
        values["sheets"]["bl"]["rows"] = [{"ten": "Hoa"}]
        assert check(template, values, "Hoa lương ngày 300 nghìn") is wrong
        assert not check(template, values, "lương tháng 9 triệu, tính lương ngày")


def test_used_units_are_no_old_reading():
    """Live 2027-01-02: 120 units stood as the old reading, and nobody had anything to pay."""
    template = LIBRARY["tien-phong-tro"]
    (sheet,) = [s for s in template["sheets"] if s["name"] == "Phòng trọ"]
    titles = {column["title"]: column["key"] for column in sheet["columns"]}
    old = titles["Điện cũ"]
    new = next(key for title, key in titles.items() if title.startswith("Điện mới"))
    price = next(i["key"] for i in sheet["inputs"] if "Giá điện" in str(i.values()))

    def held(**row):
        parts = {s["id"]: dict(inputs={}, rows=[]) for s in template["sheets"]}
        name = {titles["Phòng"]: "Phòng 1"}
        parts[sheet["id"]] = dict(inputs={price: 3500}, rows=[{**name, **row}])
        return dict(sheets=parts)

    said = "Phòng 1 dùng 120 số, mỗi số 3.500 đồng"

    def moved(source, **row):
        values = held(**row)
        sheet_templates.with_use_in_place(template, values, source)
        (found,) = values["sheets"][sheet["id"]]["rows"]
        return {key: found[key] for key in (old, new) if key in found}

    assert moved(said, **{old: 120}) == {new: 120}
    assert moved(said, **{new: 120}) == {new: 120}
    both = {old: 1000, new: 1120}
    assert moved(said, **both) == both
    for later in (
        "điện cũ phòng 1 là 120, tháng này dùng bao nhiêu ghi sau",
        "công tơ hiện tại phòng 1 là 120, cuối tháng ghi số mới",
        "dùng thu tiền trọ tháng 1, phòng 1 số cũ 120, số mới tôi tự điền",
        "hết tháng tôi nhập, số tháng trước: phòng 1 120 số",
    ):
        assert moved(later, **{old: 120}) == {old: 120}


def test_the_best_one_is_no_product():
    columns = [
        dict(key="ten", title="Món"),
        dict(key="gia", title="Giá", kind="money"),
        dict(key="note", title="Ghi chú"),
    ]
    template = dict(sheets=[dict(id="d", columns=columns)])

    def rows(*named):
        return dict(sheets=dict(d=dict(inputs={}, rows=[dict(r) for r in named])))

    best, dish = dict(ten="Cao nhất"), dict(ten="Phở", gia=45000)
    assert sheet_templates.result_rows(template, rows(dish, best))
    for name in ("Nho Nhật", "Nguyễn Cao Nhật"):
        # Accents tell a name from "nhất".
        assert not sheet_templates.result_rows(template, rows(dish, dict(ten=name)))
    noted = dict(dish, note="Rẻ nhất")
    assert not sheet_templates.result_rows(template, rows(noted, dish))


@pytest.mark.parametrize(
    ("words", "request_", "back"),
    [
        ("kết quả", "Làm tệp Excel từ kết quả đó", True),
        ("kết quả đó", "Làm tệp Excel từ kết quả đó", True),
        ("nhiệt độ", "bảng theo dõi có cột nhiệt độ", False),
        ("giá", "có cột giá trên một kg", False),
        ("biển số", "thêm cột biển số này vào", False),
    ],
)
def test_what_is_there_already_is_no_column(words, request_, back):
    assert sheet_files.refers_back(words, request_) is back


def test_a_firm_is_no_goods_of_itself():
    """Measured 2027-01-02: three firms were the suppliers and their goods."""
    sheet = dict(id="s", columns=[dict(key="ten", title="Mặt hàng")])
    firms = dict(a="Hãng A", b="Hãng B")

    def held(*names):
        rows = [dict(ten=name, gia=5) for name in names]
        return dict(sheets=dict(s=dict(inputs=firms, rows=rows)))

    template = dict(sheets=[sheet])
    assert sheet_templates.named_twice(template, held("Hãng A", "Hãng B"))
    assert not sheet_templates.named_twice(template, held("Giấy", "Hãng B"))
    # A shop that sells one thing writes it every day.
    assert not sheet_templates.named_twice(template, held("Hãng A", "Hãng A"))


def test_a_wish_for_a_column_is_no_fact():
    template = LIBRARY["tien-phong-tro"]
    for text, same in (
        ("số tiền từng phòng phải trả", True),
        ("phải trả trước ngày 5", False),
        ("khu trọ Hoa Mai", False),
    ):
        assert sheet_templates.names_a_result(template, text) is same
    wish = "ai còn nợ quá Tết thì tính thêm lãi"
    assert sheet_templates.names_a_result(template, wish, "Làm Excel từ kết quả đó")
    assert not sheet_templates.names_a_result(template, wish, f"Làm Excel, {wish}")


def test_short_amounts_of_the_reply_may_not_go_missing():
    """Measured 2027-01-02: four people were listed, and nobody had paid anything."""
    template = LIBRARY["chia-tien-nhom"]
    (sheet,) = template["sheets"]
    titles = {column["title"]: column["key"] for column in sheet["columns"]}
    reply = "1,2 triệu (An) + 800 nghìn (Bình) + 400 nghìn (Chi) = 2.400.000 đồng"

    def held(*paid):
        rows = [
            {titles["Họ và tên"]: name}
            | ({titles["Đã trả trước"]: each} if each else {})
            for name, each in zip(("An", "Bình", "Chi"), paid)
        ]
        return dict(sheets={sheet["id"]: dict(inputs={}, rows=rows)})

    today = date(2027, 1, 2)
    assert sheet_files.reply_left_out(template, held(0, 0, 0), reply, today)
    given = held(1_200_000, 800_000, 400_000)
    assert not sheet_files.reply_left_out(template, given, reply, today)


def test_a_sale_called_total_is_no_sale():
    """Measured 2027-01-02: a day and the word "Tổng" stood as a fourth sale."""
    columns = [
        dict(key="ngay", kind="date"),
        dict(key="hang"),
        dict(key="sl", kind="number"),
    ]
    rows = [dict(ngay=1, hang=name, sl=n) for name, n in (("Trà", 60), ("Cà phê", 45))]
    last = dict(ngay=1, hang="Tổng", sl=None)
    assert sheet_templates.without_sum_row([*rows, last], columns) == rows
    other = dict(ngay=None, hang="Sinh tố", sl=None)
    assert sheet_templates.without_sum_row([*rows, other], columns) == [*rows, other]


def test_a_table_that_works_nothing_out_is_no_place_for_a_result():
    """Measured 2027-01-02: what four friends had paid stood as wages in a table of bonuses."""
    template = sheet_templates.library()["thuong-tet"]
    (sheet,) = template["sheets"]
    money = next(c["key"] for c in sheet["columns"] if c["title"] == "Mức lương")
    name = next(c["key"] for c in sheet["columns"] if c["title"] == "Họ và tên")
    rows = [{name: "An", money: 1_200_000}, {name: "Bình", money: 800_000}]
    values = dict(sheets={sheet["id"]: dict(inputs={}, rows=rows)})
    assert sheet_templates.nothing_comes_out(template, values, None)
    # "Lương tôi tự điền sau": without money the table waits for it.
    waiting = dict(sheets={sheet["id"]: dict(inputs={}, rows=[{name: "An"}])})
    assert not sheet_templates.nothing_comes_out(template, waiting, None)
    sales = sheet_templates.library()["doanh-thu-san-pham"]
    (sheet,) = sales["sheets"]
    keys = {c["title"]: c["key"] for c in sheet["columns"]}
    rows = [
        {keys["Sản phẩm"]: "Phở", keys["Số lượng bán"]: 140, keys["Giá bán"]: 45_000}
    ]
    values = dict(sheets={sheet["id"]: dict(inputs={}, rows=rows)})
    assert not sheet_templates.nothing_comes_out(sales, values, None)
