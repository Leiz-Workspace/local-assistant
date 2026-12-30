"""Current-row structured references become A1 cells before the formula check (ADR-203 §21).

Live 2026-12-05: the xlsx planner wrote =ROUND([@Dân số]/[@Diện tích (km²)], 2) for a density
column; the formula grammar refused it and the whole workbook of a six-step turn failed.
The host now rewrites a reference whose name matches exactly one header to that column's
cell on the formula's own row; the result is checked in full like every formula.
"""

import copy
import io
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from openpyxl import load_workbook

from apps.harness.chat_tools import parse_command
from apps.harness.document_tools import write_plan
from src.application.services.office_plan_contract import (
    OfficePlanError,
    current_row_references,
    validate_plan,
)
from tests.test_document_tools import (  # noqa: F401
    Planner,
    needs_sandbox,
    run_turn,
    store,
    tools_for,
)
from tests.test_plan_truncated_retry import Sequence

HEADERS = ["Thành phố", "Diện tích (km²)", "Dân số", "Mật độ dân số (người/km²)"]


def workbook(*formulas, header=True, headers=HEADERS):
    """Return a header sheet whose last column holds the given formulas, one per row."""
    rows = [list(headers)]
    for index, formula in enumerate(formulas):
        rows.append([f"TP{index}", 100.0 + index, 1000 + index, {"formula": formula}])
    return {
        "title": "Dân số",
        "sheets": [{"name": "So_sanh", "header": header, "rows": rows}],
    }


def formulas(plan):
    return [row[3]["formula"] for row in plan["sheets"][0]["rows"][1:]]


def test_the_live_density_formula_becomes_a1_cells_of_its_row():
    plan = validate_plan(
        "xlsx",
        workbook(
            "=ROUND([@Dân số]/[@Diện tích (km²)], 2)",
            "=ROUND([@Dân số]/[@Diện tích (km²)], 2)",
        ),
    )
    assert formulas(plan) == ["=ROUND(C2/B2, 2)", "=ROUND(C3/B3, 2)"]


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        ("=[@[Diện tích (km²)]]*2", "=B2*2"),
        ("=[@dân SỐ]-[@ Thành phố ]", "=C2-A2"),
        ('=IF([@Dân số]>0,"[@Dân số]","")', '=IF(C2>0,"[@Dân số]","")'),
    ],
)
def test_reference_forms(formula, expected):
    assert formulas(validate_plan("xlsx", workbook(formula))) == [expected]


@pytest.mark.parametrize(
    "formula",
    [
        "=[@Không có]/2",
        "=Table1[Dân số]",
        "=[#This Row]",
        "=[@Dân số]'",
        # Review 2026-12-05: a prefix may name another table or sheet, so it is never dropped.
        "=Table1[@Dân số]+1",
        "=SUM(Bảng[@Dân số])",
        "=So_sanh![@Dân số]*2",
        "=A1[@Thành phố]",
        "=SUM(So_sanh!A2:[@Dân số])",
    ],
)
def test_an_unresolved_reference_is_still_refused(formula):
    with pytest.raises(OfficePlanError) as error:
        validate_plan("xlsx", workbook(formula))
    assert error.value.code == "formula_refused"


def test_a_duplicate_header_is_never_guessed():
    headers = ["Tên", "Giá", "Giá", "Tổng"]
    with pytest.raises(OfficePlanError):
        validate_plan("xlsx", workbook("=[@Giá]*2", headers=headers))


def test_a_sheet_declared_without_a_header_is_not_rewritten():
    with pytest.raises(OfficePlanError):
        validate_plan("xlsx", workbook("=[@Dân số]/2", header=False))


def test_an_unset_header_flag_still_reads_the_first_row():
    """Live 2026-12-05: the plan that wrote [@Dân số] left header unset."""
    raw = workbook("=[@Dân số]/[@Diện tích (km²)]")
    del raw["sheets"][0]["header"]
    assert formulas(validate_plan("xlsx", raw)) == ["=C2/B2"]


def test_a_header_name_is_never_written_into_the_formula():
    """Only a column letter and the row number replace a reference, whatever the header says."""
    headers = ["A", 'x")+HYPERLINK("http://e', "Dân số", "Tổng"]
    assert current_row_references('=[@x")+HYPERLINK("http://e]', headers, 2) == "=B2"
    assert current_row_references("=[@Dân số]", headers, 7) == "=C7"


def test_a_formula_without_references_is_returned_unchanged():
    assert current_row_references("=SUM(B2:B3)", HEADERS, 2) == "=SUM(B2:B3)"
    assert current_row_references(None, HEADERS, 2) is None


def test_the_worker_payload_rewrites_the_same_way():
    """The sandbox validates the decoded plan again, so it writes the same A1 formula."""
    raw = workbook("=[@Dân số]/[@Diện tích (km²)]")
    before = copy.deepcopy(raw)
    first = validate_plan("xlsx", raw)
    second = validate_plan("xlsx", raw, allow_images=True)
    assert formulas(first) == formulas(second) == ["=C2/B2"]
    assert raw == before


@pytest.mark.asyncio
async def test_write_plan_accepts_the_live_plan_without_a_retry():
    planner = Sequence(workbook("=ROUND([@Dân số]/[@Diện tích (km²)], 2)"))
    app = SimpleNamespace(
        state=SimpleNamespace(product_harness=SimpleNamespace(inference=planner))
    )
    call = parse_command([{"role": "user", "content": "/xlsx dân số"}])
    call.evidence = ()
    _, plan = await write_plan(
        SimpleNamespace(app=app, clock=lambda: None), uuid4(), call, "xlsx", []
    )
    assert len(planner.calls) == 1
    assert formulas(plan) == ["=ROUND(C2/B2, 2)"]


def test_a_second_table_on_the_sheet_is_not_read_against_the_first_header():
    """Review 2026-12-05: [@Dân số] in a stacked summary table must not read column B."""
    raw = {
        "title": "Hai bảng",
        "sheets": [
            {
                "name": "Bang",
                "rows": [
                    ["Tỉnh", "Dân số", "Diện tích"],
                    ["HN", 8000000, 3359, {"formula": "=[@Dân số]/[@Diện tích]"}],
                    [None],
                    ["Vùng", "Tỷ lệ", "Dân số", "Gấp đôi"],
                    ["Bắc", 0.3, 1000, {"formula": "=[@Dân số]*2"}],
                ],
            }
        ],
    }
    with pytest.raises(OfficePlanError) as error:
        validate_plan("xlsx", raw)
    assert error.value.code == "formula_refused"
    raw["sheets"][0]["rows"] = raw["sheets"][0]["rows"][:2]
    plan = validate_plan("xlsx", raw)
    assert plan["sheets"][0]["rows"][1][3]["formula"] == "=B2/C2"


def test_a_second_header_row_without_a_blank_row_also_ends_the_table():
    raw = workbook("=[@Dân số]*2")
    raw["sheets"][0]["rows"].insert(2, ["Vùng", "Tỷ lệ", "Ghi chú", "Kết quả"])
    raw["sheets"][0]["rows"].append(["Bắc", 0.3, 5, {"formula": "=[@Dân số]*2"}])
    with pytest.raises(OfficePlanError):
        validate_plan("xlsx", raw)


@needs_sandbox
@pytest.mark.asyncio
@pytest.mark.parametrize("header", [True, None])
async def test_the_sandbox_writes_the_rewritten_formula(store, header):  # noqa: F811
    """The worker validates the decoded plan again and writes the same A1 formula."""
    raw = workbook(
        "=ROUND([@Dân số]/[@Diện tích (km²)], 2)",
        "=ROUND([@Dân số]/[@Diện tích (km²)], 2)",
    )
    if header is None:
        del raw["sheets"][0]["header"]
    owner = uuid4()
    outcome = await run_turn(
        tools_for(store, Planner(raw)), "/xlsx dân số", owner=owner
    )
    assert outcome.state == "done", outcome.code
    assert outcome.result["formulas"] == 2 and outcome.result["text_formulas"] == 0
    _, stream = store.open(owner, UUID(outcome.result["artifact_id"]))
    with stream:
        sheet = load_workbook(io.BytesIO(stream.read())).active
    assert "_" not in sheet.title
    assert sheet["D4"].value == "=ROUND(C4/B4, 2)"
    assert sheet["D5"].value == "=ROUND(C5/B5, 2)"


@pytest.mark.parametrize(
    "extra",
    [
        ["", "km²", "người", ""],
        ["Ghi chú", "số liệu 2025"],
    ],
)
def test_a_units_row_under_the_header_keeps_the_table(extra):
    """Review 2026-12-05: a units or note row right under the header is not a new table."""
    raw = workbook("=[@Dân số]/[@Diện tích (km²)]", "=[@Dân số]/[@Diện tích (km²)]")
    raw["sheets"][0]["rows"].insert(1, extra)
    assert formulas_after(validate_plan("xlsx", raw), 2) == ["=C3/B3", "=C4/B4"]


def test_a_text_row_after_the_data_ends_the_table():
    raw = workbook("=[@Dân số]*2")
    raw["sheets"][0]["rows"].append(["Miền Bắc", "(vùng)"])
    raw["sheets"][0]["rows"].append(["Bắc", 0.3, 5, {"formula": "=[@Dân số]*2"}])
    with pytest.raises(OfficePlanError):
        validate_plan("xlsx", raw)


def test_a_repeated_header_name_ends_the_table_even_with_a_year_header():
    raw = workbook("=[@Dân số]*2")
    raw["sheets"][0]["rows"].append(["Năm", 2024, "Dân số", 2025])
    raw["sheets"][0]["rows"].append(["Bắc", 0.3, 5, {"formula": "=[@Dân số]*2"}])
    with pytest.raises(OfficePlanError):
        validate_plan("xlsx", raw)


def formulas_after(plan, skip):
    return [
        row[3]["formula"]
        for row in plan["sheets"][0]["rows"][skip:]
        if len(row) > 3 and type(row[3]) is dict
    ]
