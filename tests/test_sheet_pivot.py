"""The PivotTable of the summary template: figures by the host, a real table in the file (ADR-243)."""

import io
import zipfile

import pytest

from src.application.services import sheet_templates
from src.application.services.office_plan_contract import OfficePlanError, validate_plan
from src.infrastructure import office_create
from src.infrastructure.office_create import OfficeWorker

SOLD = [
    ("Lan", "Cà phê", 3000000),
    ("Lan", "Trà", 1500000),
    ("Hùng", "Cà phê", 2400000),
    ("hùng", "Trà", 1200000),
    ("Mai", "Bánh", 900000),
    ("Lan", "Cà phê", 1800000),
]


def plan_of(sold):
    """The workbook of the summary template for these sales."""
    rows = [dict(nhom=who, mon=what, tien=paid) for who, what, paid in sold]
    template = sheet_templates.library()["tong-hop-hai-chieu"]
    return sheet_templates.workbook(template, {"sheets": {"d": {"rows": rows}}})


def table(plan):
    """The values of the pivot sheet from its heading down."""
    return [[cell["value"] for cell in row] for row in plan["sheets"][-1]["rows"][3:]]


def test_the_host_adds_the_figures_up():
    """Names that differ only in capitals are one name, as in Excel."""
    plan = plan_of(SOLD)
    assert plan["sheets"][-1]["name"] == "PivotTable"
    assert table(plan)[1:] == [
        ["Nhóm (nhân viên, khu vực, bộ phận)", "Bánh", "Cà phê", "Trà", "Tổng cộng"],
        ["Hùng", None, 2400000, 1200000, 3600000],
        ["Lan", None, 4800000, 1500000, 6300000],
        ["Mai", 900000, None, None, 900000],
        ["Tổng cộng", 900000, 7200000, 2700000, 10800000],
    ]


def test_many_goods_go_down_and_the_sellers_across():
    """Sixty columns can not be read; the field with few names stands across."""
    many = [("Lan" if n % 2 else "Hùng", f"Món {n:02}", 1000) for n in range(20)]
    pivot = plan_of(many)["sheets"][-1]["pivot"]
    assert pivot["columns"] == ["Hùng", "Lan"] and len(pivot["rows"]) == 20


@pytest.mark.parametrize(
    ("sold", "columns"),
    [
        ([("Lan", None, 5), ("Hùng", "Trà", 7)], []),
        ([(None, "Trà", 5)], None),
        ([], None),
    ],
)
def test_money_without_a_name_is_never_left_out(sold, columns):
    """A row without goods keeps its money in a table by seller; without seller there is none."""
    plan = plan_of(sold)
    pivot = plan["sheets"][-1].get("pivot")
    assert (pivot and pivot["columns"]) == columns
    if pivot:
        assert table(plan)[-1] == ["Tổng cộng", 12]


@pytest.mark.parametrize(
    "change",
    [
        {"source": "Không có"},
        {"source": "PivotTable"},
        {"range": "A4:G4000"},
        {"value": 40},
        {"row": 7},
        {"columns": []},
        {"rows": []},
    ],
)
def test_the_contract_refuses_a_table_off_its_sheet(change):
    """The plan crosses into the sandbox, so its places are checked again."""
    plan = plan_of(SOLD)
    assert validate_plan("xlsx", plan)
    plan["sheets"][-1]["pivot"].update(change)
    with pytest.raises(OfficePlanError):
        validate_plan("xlsx", plan)


@pytest.mark.skipif(not office_create.ready("xlsx"), reason="needs bwrap")
@pytest.mark.asyncio
async def test_the_file_holds_a_real_pivot_table():
    """Excel builds it again on opening; the empty lines for more rows show no blank name."""
    from openpyxl import load_workbook

    content, _ = await OfficeWorker().create("xlsx", plan_of(SOLD), [])
    with zipfile.ZipFile(io.BytesIO(content)) as package:
        names = package.namelist()
    assert "xl/pivotTables/pivotTable1.xml" in names
    assert not [name for name in names if "pivotCacheRecords" in name]
    sheet = load_workbook(io.BytesIO(content))["PivotTable"]
    (found,) = sheet._pivots
    assert found.location.ref == "A4:E9" and sheet["E9"].value == 10800000
    assert found.cache.refreshOnLoad and found.cache.cacheSource.worksheetSource.sheet
    names = found.cache.cacheFields[4].sharedItems._fields
    assert [getattr(item, "v", None) for item in names] == ["Hùng", "Lan", "Mai", None]
    assert [item.h for item in found.pivotFields[4].items][3] is True


def test_a_month_without_a_day_is_counted_in_its_month():
    """The user said "tháng 10" and no day; every month of the summary was 0 (2026-12-29)."""
    template = sheet_templates.library()["tong-hop-hai-chieu"]
    rows = [dict(nhom="Huế", mon="Doanh thu", th=11, tien=40000000)]
    page = sheet_templates.workbook(template, {"sheets": {"d": {"rows": rows}}})
    formulas = [
        cell.get("formula") for row in page["sheets"][0]["rows"] for cell in row
    ]
    assert any(text and "MONTH(" in text and "IF(C" in text for text in formulas)
