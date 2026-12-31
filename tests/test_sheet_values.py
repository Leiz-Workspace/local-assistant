"""The results the host works out for its own formulas (ADR-240)."""

from datetime import date

import pytest

from src.application.services.sheet_values import NoResult, Results, SheetError

TODAY = date(2026, 12, 28)


def result(formula, *rows):
    """The result of one formula in a sheet under the given rows."""
    cells = [[{"value": value} for value in row] for row in rows]
    plan = {"sheets": [{"name": "Bảng", "rows": [*cells, [{"formula": formula}]]}]}
    return Results(plan, TODAY).cell("Bảng", len(cells) + 1, 1)


@pytest.mark.parametrize(
    "formula, expected",
    [
        ("=2+3*4^2", 50.0),
        ("=(2+3)*-4", -20.0),
        ("=10%*200", 20.0),
        ('="Quý "&1', "Quý 1"),
        ("=ROUND(2.5,0)", 3.0),
        ("=ROUND(-2.5,0)", -3.0),
        ("=ROUND(1234567,-3)", 1235000.0),
        ("=ROUNDUP(2.01,0)", 3.0),
        ("=ROUND(-PMT(0.09/12,120,800000000),0)", 10134062.0),
        ("=EDATE(46053,1)", 46081.0),
        ("=TODAY()", 46384.0),
        ('=IF(A9="","",1/0)', ""),
        ('=IFERROR(1/0,"không có")', "không có"),
        ('=CHOOSE(WEEKDAY(TODAY()),"CN","Hai","Ba")', "Hai"),
    ],
)
def test_a_formula_comes_to_what_excel_shows(formula, expected):
    assert result(formula) == expected


def test_ranges_skip_text_and_empty_cells():
    rows = [["An", 3.0], ["Bình", None], ["An", 4.0]]
    assert result("=SUM(A1:B3)", *rows) == 7.0
    assert result('=SUMIF($A$1:$A$3,"an",$B$1:$B$3)', *rows) == 7.0
    assert result('=COUNTIF(B1:B3,">=4")', *rows) == 1.0
    assert result('=SUMPRODUCT(B1:B3*(B1:B3<>""))', *rows) == 7.0
    assert result("=RANK(B1,B1:B3)", *rows) == 2.0
    assert result('=SUMIFS(B1:B3,A1:A3,"an",B1:B3,">3")', *rows) == 4.0
    assert result('=COUNTIFS(A1:A3,"an",B1:B3,">=3")', *rows) == 2.0


def test_a_price_is_looked_up_by_its_code():
    """INDEX and MATCH, exact match only."""
    rows = [["CF01", 25000.0], ["TS02", 30000.0], ["BM03", None]]
    look = '=INDEX(B1:B3,MATCH("{}",A1:A3,0))'
    assert result(look.format("ts02"), *rows) == 30000.0
    assert result('=IFERROR(INDEX(B1:B3,MATCH("X",A1:A3,0)),"")', *rows) == ""
    with pytest.raises(SheetError):
        result(look.format("X"), *rows)
    with pytest.raises(SheetError):
        result("=INDEX(B1:B3,4)", *rows)
    with pytest.raises(NoResult):
        result('=MATCH("TS02",A1:A3,1)', *rows)


@pytest.mark.parametrize(
    "formula, error",
    [
        ("=IRR(A1:A3)", NoResult),
        ("=A1", NoResult),
        ("=[1]Sổ!A1", NoResult),
        ("=1/0", SheetError),
        ("=AVERAGE(B1:B3)", SheetError),
        ("=SUM(1,2", NoResult),
    ],
)
def test_what_is_not_known_has_no_result(formula, error):
    """The first cell refers to itself; nothing is guessed."""
    with pytest.raises(error):
        result(formula)


@pytest.mark.parametrize(
    "formula",
    [
        '=SUMIF(A1:A3,"a*",B1:B3)',
        '=COUNTIF(A1:A3,"?")',
        '=COUNTIF(A1:A3,"")',
        '=COUNTIF(A1:A3,"<>")',
        '=COUNTIF(A1:A3,">an")',
        '=COUNTIF(B1:B3,"1/1/2026")',
        "=COUNTIF(A1:A3,5)",
        '=IFERROR(MATCH("a*",A1:A3,0),0)',
        "=IFERROR(A3*2,0)",
        "=SUMPRODUCT(B1:B3>1)",
        "=IF(A1<A2,1,0)",
        "=SUM(A1:XFD1048576)",
    ],
)
def test_what_excel_reads_in_its_own_way_has_no_result(formula):
    """The host said 0 where Excel counts 3, and told the model to state that number."""
    with pytest.raises(NoResult):
        result(formula, ["an", 1.0], ["bình", 2.0], ["5", 3.0])


def test_a_root_of_a_negative_number_is_an_error():
    with pytest.raises(SheetError):
        result("=(-8)^(1/3)")


def test_a_text_that_doubles_in_every_row_stays_small():
    """A 6 KB workbook could have asked for gigabytes."""
    rows = [[{"value": "x" * 8}], *([{"formula": f"=A{n}&A{n}"}] for n in range(1, 60))]
    results = Results({"sheets": [{"name": "X", "rows": rows}]}, TODAY)
    kept = [value for value in results.known.values() if isinstance(value, str)]
    assert max(map(len, kept)) <= 2000 and results.shown("X", 60, 1) is None


def test_a_long_chain_of_rows_is_read():
    """A loan over thirty years: every row takes its start from the row above."""
    rows = [[{"value": 1}], *([{"formula": f"=A{n}+1"}] for n in range(1, 2000))]
    results = Results({"sheets": [{"name": "Vay", "rows": rows}]}, TODAY)
    assert results.shown("Vay", 2000, 1) == 2000.0
