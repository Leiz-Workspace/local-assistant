"""What the host settles about a program and the turn's files (ADR-252 §2.7, ADR-209).

The faults of the trial of 2026-12-31: a right chart thrown away because its program opened no
file, a header below a title that made pandas fail, a missing import and formula results the
answer made up. Software checks only.
"""

import dataclasses
import io
from uuid import uuid4

import openpyxl
import pytest

from apps.harness import edit_plan_tool, program_files
from apps.harness.code_tool import run_code_tool
from apps.harness.program_files import (
    header_notes,
    opening_note,
    retyped_rows,
    strange_figures,
    with_usual_imports,
)
from src.application.services.agent_loop import repeat_note
from src.infrastructure.artifact_store import ArtifactStore
from tests.code_run_support import minimal_venv, probed_runner, requires_sandbox
from tests.test_code_run_ten_files import asked, months
from tests.test_code_run_tool import FakeRunner, outcome

__all__ = ["minimal_venv"]
COSTS = [
    ["Điện", "EVN", 1850000],
    ["Nước", "Sawaco", 420000],
    ["Internet", "VNPT", 330000],
    ["Văn phòng phẩm", "Hồng Hà", 765000],
    ["Vệ sinh", "Sạch Xanh", 1200000],
]


@pytest.fixture
def store(tmp_path):
    opened = ArtifactStore(tmp_path / "state", free_reserve_bytes=0)
    yield opened
    opened.close()


def saved(book):
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


def cost_sheet(title=True, share=None):
    """The trial's sheet: a merged title, the header in row 2 and a total without a result."""
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Chi phí"
    if title:
        sheet.append(["BẢNG CHI PHÍ THÁNG 11"])
        sheet.merge_cells("A1:C1")
    sheet.append(["Khoản chi", "Nhà cung cấp", "Số tiền"])
    for row in COSTS:
        sheet.append(row)
    first = 3 if title else 2
    sheet.append(["Tổng cộng", None, f"=SUM(C{first}:C{first + 4})"])
    if share:
        sheet["D2"] = "Phần trăm"
        for row in range(3, 8):
            sheet[f"D{row}"] = f"=C{row}/$C$8"
            sheet[f"D{row}"].number_format = share
    return saved(book)


SHEET = ("chi-phi.xlsx", cost_sheet())
MONTH = ("thang.csv", b"ngay,tien\n01/01/2026,8350000\n02/01/2026,4700000\n")


# --- K1: the figures of a program, not the files it opened ------------------------------------


@pytest.mark.parametrize(
    "code",
    [
        "x = [1850000, 420000, 330000, 765000, 1200000]",
        "x = [1.85, 0.42, 0.33, 0.765, 1.2]",
        "x = {'Điện': 1850, 'Nước': 420, 'Internet': 330}",
        "x = [('Điện', 1850000), ('Nước', 420000), ('Internet', 330000)]",
        "x = [{'k': 'Điện', 't': 1850000}, {'k': 'Nước', 't': 420000}, {'k': 'W', 't': 330000}]",
        # Shares of the total, and a last part that completes it.
        "x = [40.5, 9.2, 7.2, 16.8, 26.3]",
        "x = [1850000, 1200000, 1515000]",
        # The layout of a chart beside known figures: colours, years, widths.
        "x = [1850000, 420000, 330000]\ny = [0.1, 0, 0]\nz = [3, 17, 90, 41]",
        "x = [1850000, 420000, 330000]\nc = [(31,119,180), (255,127,14), (44,160,44)]",
        "x = [1850000, 420000, 330000]\ny = [2019, 2021, 2022]\nw = [25, 18, 47]",
        # A number too large for a float settles nothing.
        "x = [" + "9" * 400 + ", 2, 7]",
        # No figures of a chart at all.
        "x = [2023, 2024, 2025]\nplt.xticks([0, 5, 10, 15])",
        "print(100e6 * 1.07 ** 5)",
        "this is no program [7, 91, 13]",
    ],
)
def test_figures_that_stand_in_the_files_are_known(code):
    assert strange_figures(code, [SHEET], ()) == ()


@pytest.mark.parametrize(
    ("code", "odd"),
    [
        ("x = [1990000, 420000, 330000]", (1990000,)),
        ("x = [17.3, 55.1, 91.7]", (17.3, 55.1, 91.7)),
        ("x = (13130000, 14270000, 12910000)", (13130000, 14270000, 12910000)),
        (
            "pd.read_csv(io.StringIO('t,tien\\n1,13130000\\n2,14270000\\n4,12910000'))",
            (13130000, 14270000, 12910000),
        ),
    ],
)
def test_figures_that_stand_nowhere_are_named(code, odd):
    assert strange_figures(code, [SHEET], ()) == odd


def test_the_sum_of_a_file_and_the_words_of_the_chat_are_known():
    sums = "x = [13.05, 14.4, 12.25]"
    assert strange_figures(sums, [MONTH], ()) == (14.4, 12.25)
    said = ("Tháng 2 là 14.400.000 đồng", "tháng 4: 12,25 triệu")
    assert strange_figures(sums, [MONTH], said) == ()
    # A sum by label, which a small table lets the model work out.
    table = ("a.csv", b"vung,tien\nBac,15000\nNam,21000\nBac,16000\nTrung,9000\n")
    assert strange_figures("x = [31000, 21000, 9000]", [table], ()) == ()


TITLED = b"BAO CAO CHI\nkhoan,tien\nDien,1850000\nNuoc,420000\nNet,330000"


@pytest.mark.parametrize(
    ("name", "content", "typed"),
    [
        ("chi.csv", TITLED, "[1850000, 420000, 330000]"),
        ("chi.csv", TITLED, "[71.2, 16.2, 12.7]"),
        (
            "dot.csv",
            b"k,t\nA,850.000\nB,420.000\nC,330.000",
            "[850000, 420000, 330000]",
        ),
        ("dot.csv", b"k;t\nA;850.000\nB;420.000\nC;330.000", "[53.1, 26.2, 20.6]"),
        (
            "a.json",
            b'[{"k":"A","v":517},{"k":"B","v":233},{"v":991}]',
            "[517, 233, 991]",
        ),
        ("a.log", b"loi=517,233,991", "[517, 233, 991]"),
        # The totals of the rows, and the rows of each label.
        ("q.csv", b"k,a,b\nA,517,233\nB,991,18\nC,46,95", "[750, 1009, 141]"),
        (
            "q.csv",
            b"k,x\n" + b"A,1\n" * 37 + b"B,1\n" * 23 + b"C,1\n" * 14,
            "[37, 23, 14]",
        ),
    ],
)
def test_the_cells_of_usual_files_are_known(name, content, typed):
    assert strange_figures(f"x = {typed}", [(name, content)], ()) == ()


def test_the_cells_of_a_sheet_that_holds_amounts_as_text_are_known():
    book = openpyxl.Workbook()
    for row in (
        ["Khoản", "Tiền"],
        ["A", "1.850.000 đ"],
        ["B", "420.000 đ"],
        ["C", "7 đ"],
    ):
        book.active.append(row)
    assert strange_figures("x=[1850000,420000,7]", [("a.xlsx", saved(book))], ()) == ()


def test_the_share_of_each_file_is_known():
    files = [
        (f"t{n}.csv", b"ngay,tien\n1,%d\n2,%d" % (n * 90, n * n)) for n in (3, 5, 8)
    ]
    totals = [279, 475, 784]
    shares = [round(100 * total / sum(totals), 1) for total in totals]
    assert strange_figures(f"x = {shares}", files, ()) == ()


@pytest.mark.parametrize(
    "said", ["Bắc:517, Nam:233, Trung:991", "517,233,991", "517k, 0,233tr, 991 nghìn"]
)
def test_figures_the_user_typed_are_known(said):
    assert strange_figures("x = [517, 233, 991]", [MONTH], (said,)) == ()
    assert (
        strange_figures("x = [4.5, 2.3, 9.1]", [MONTH], ("4tr5, 2tr3 và 9tr1",)) == ()
    )


@pytest.mark.parametrize("name", ["may-chu.log", "tinh.py"])
def test_a_log_beside_the_data_does_not_switch_the_check_off(name):
    made_up = "x = [13130000, 14270000, 12910000]"
    files = [("chi.csv", TITLED), (name, b"2026 INFO 7\n")]
    assert len(strange_figures(made_up, files, ())) == 3


def test_a_file_that_is_not_read_whole_settles_nothing(monkeypatch):
    monkeypatch.setattr("apps.harness.program_files.MOST_CELLS", 10)
    assert strange_figures("x = [517, 233, 991]", [SHEET], ()) == ()
    assert strange_figures("x = [517, 233, 991]", [("a.xlsx", b"PK")], ()) == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("typed", "needed", "told"),
    [
        ("[10, 40, 70, 90]", None, False),
        ("[517, 233, 991]", True, True),
        ("[517, 233, 991]", False, False),
    ],
)
async def test_unknown_figures_are_told_and_no_result_is_lost(
    store, typed, needed, told
):
    """haitep-9: the right chart was thrown away because its program opened no file.

    Figures worked out from a file look like made-up ones, so the result is kept either way.
    """
    questions = []

    async def must_read():
        questions.append(True)
        return needed

    owner = uuid4()
    kept = ("so.csv", b"a,b\n1,2\n")
    runner = FakeRunner(outcome(opened=(), stdout=b"done", files=(kept,)))
    result = await run_code_tool(
        runner,
        store,
        owner,
        uuid4(),
        {"code": f"x = {typed}"},
        inputs=months(store, owner),
        must_read=must_read,
    )
    assert len(result.artifacts) == 1 and result.display["status"] == "completed"
    assert "done" in result.text and result.display["stdout"].endswith("done")
    assert len(questions) == (0 if needed is None else 1)
    for text in (result.text, result.display["stdout"]):
        assert ("517, 233, 991" in text) is told
    assert result.display.get("unchecked") == ("517, 233, 991" if told else None)


@pytest.mark.asyncio
async def test_figures_of_an_earlier_step_are_known(store):
    owner = uuid4()
    result = await run_code_tool(
        FakeRunner(outcome(opened=())),
        store,
        owner,
        uuid4(),
        {"code": "x = [517, 233, 991]"},
        inputs=months(store, owner),
        must_read=asked(True),
        seen=("Bac 517\nNam 233\nTrung 991",),
    )
    assert "unchecked" not in result.display


# --- K2: the row of the header ----------------------------------------------------------------


def test_the_row_of_the_header_is_told():
    notes = header_notes([SHEET, ("plain.xlsx", cost_sheet(title=False)), MONTH])
    (note,) = [note for note in notes if note.startswith("Header row")]
    assert "names are in row 2" in note
    assert 'pd.read_excel("chi-phi.xlsx", sheet_name="Chi phí", header=1)' in note
    assert 'Columns: "Khoản chi", "Nhà cung cấp", "Số tiền".' in note
    titled = ("b.csv", "BÁO CÁO,,\nTháng,Tiền,Ghi chú\n1,5,\n2,6,\n".encode())
    (note,) = header_notes([titled, ("hong.xlsx", b"PK")])
    assert 'pd.read_csv("b.csv", header=1)' in note


def test_the_formula_cells_without_a_result_are_told():
    """A pie chart failed on the empty total of an edited copy, and nothing told why."""
    book = openpyxl.Workbook()
    book.active.title = "Chi phí"
    for row in (
        ["CHI PHÍ THÁNG 11"],
        ["Khoản chi", "Số tiền", "Phần trăm"],
        ["Điện", 5, "=B3/B5"],
        ["Nước", 6, "=B4/B5"],
        ["Tổng cộng", "=SUM(B3:B4)"],
    ):
        book.active.append(row)
    header, empty = header_notes([("chi-phi - bản sửa.xlsx", saved(book))])
    assert header.startswith('Header row: the table in "chi-phi - bản sửa.xlsx" has')
    assert '"chi-phi - bản sửa.xlsx" as empty (NaN): "Chi phí" B5, C3:C4.' in empty
    book = openpyxl.Workbook()
    for row in (["Khoản chi", "Số tiền"], ["Điện", 5], ["Nước", 6]):
        book.active.append(row)
    assert header_notes([("plain.xlsx", saved(book))]) == []


def test_a_column_is_named_as_pandas_has_it():
    book = openpyxl.Workbook()
    header = ["Khoản chi ", "Số tiền\n(đồng)", 2024, 2025.0, None]
    for row in (["BÁO CÁO"], header, ["A", 5, 6, 7, 8], ["B", 6, 7, 8, 9]):
        book.active.append(row)
    (note,) = header_notes([("a.xlsx", saved(book))])
    assert r'Columns: "Khoản chi ", "Số tiền\n(đồng)", 2024, 2025.' in note


@pytest.mark.parametrize(
    ("text", "row", "call"),
    [
        ("BÁO CÁO CHI\nKhoản,NCC,Tiền\nA,B,5\nC,D,6", 2, "header=1)"),
        ("BÁO CÁO,,\n,,\nKhoản,NCC,Tiền\nA,B,5\nC,D,6", 3, "header=2)"),
        ("BÁO CÁO\n\nKhoản,NCC,Tiền\nA,B,5\nC,D,6", 3, "header=1)"),
        (
            "BÁO CÁO;;\nKhoản;NCC;Tiền\nA;B;5,5\nC;D;6,5",
            2,
            'sep=";", decimal=",", header=1)',
        ),
        ("BÁO CÁO\nKhoản\tNCC\tTiền\nA\tB\t5\nC\tD\t6", 2, r'sep="\t", header=1)'),
    ],
)
def test_the_call_of_the_note_reads_a_titled_csv(text, row, call):
    (note,) = header_notes([("b.csv", text.encode())])
    assert f"names are in row {row}." in note and call in note
    assert 'Columns: "Khoản", "NCC", "Tiền".' in note
    pandas = pytest.importorskip("pandas")
    parsed = {"sep": ";"} if ";" in text else {"sep": "\t"} if "\t" in text else {}
    header = int(call.rpartition("header=")[2][:-1])
    table = pandas.read_csv(io.StringIO(text), header=header, **parsed)
    assert list(table.columns) == ["Khoản", "NCC", "Tiền"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["error", "completed"])
async def test_a_failed_program_reads_where_the_header_is(store, status):
    from tests.test_agent_file_code import upload

    owner = uuid4()
    kept = upload(store, owner, "chi-phi.xlsx", SHEET[1])
    from types import SimpleNamespace
    from uuid import UUID

    from src.application.services.code_intent import code_inputs

    inputs = code_inputs(
        [SimpleNamespace(name="chi-phi.xlsx", file_id=UUID(kept["id"]), content="-")],
        lambda _: ("chi-phi.xlsx", len(SHEET[1])),
    )
    ran = outcome(status, stderr=b"KeyError: 'Khoan chi'\n")
    ran = dataclasses.replace(ran, exit_code=int(status == "error"))
    result = await run_code_tool(
        FakeRunner(ran), store, owner, uuid4(), {"code": "x"}, inputs=inputs
    )
    assert ("header=1" in result.text) is (status == "error")


# --- K3: a forgotten import, and the same program again ---------------------------------------


@pytest.mark.parametrize(
    ("code", "added"),
    [
        (
            "import matplotlib.pyplot as plt\ndf = pd.DataFrame()",
            "import pandas as pd\n",
        ),
        ("x = np.array([1])\nplt.plot(x)", "import numpy as np\nimport matplotlib"),
        (
            '"""Doc."""\nfrom __future__ import annotations\n\npd.NA',
            "import pandas as pd\n",
        ),
        ("from __future__ import annotations; x = pd.NA", "annotations; import pandas"),
        ('"""Đọc."""; x = pd.NA', "import pandas as pd; x"),
        ("import pandas as pd\npd.NA", None),
        ("def f(pd):\n    return pd.x", None),
        ("for np in (1, 2):\n    print(np)", None),
        ("from tools import *\npd.NA", None),
        ("pd.NA ((", None),
        ("print('pd.NA')", None),
    ],
)
def test_a_usual_import_is_added_where_it_is_missing(code, added):
    ready = with_usual_imports(code)
    if added is None:
        assert ready == code
        return
    assert added in ready and with_usual_imports(ready) == ready
    compile(ready, "main.py", "exec")


@requires_sandbox
@pytest.mark.asyncio
async def test_a_program_without_its_import_runs(minimal_venv, store):
    runner = await probed_runner(minimal_venv)
    try:
        result = await run_code_tool(
            runner, store, uuid4(), uuid4(), {"code": "print(pd is not None)"}
        )
    finally:
        await runner.close()
    # The small venv of the tests has no pandas: the import itself is what now fails.
    assert "import pandas as pd" in result.display["code"]
    assert "NameError" not in result.display["stderr"]


def test_the_same_failed_program_reads_its_error_again():
    args = {"code": "x"}
    observation = (
        "[UNTRUSTED TOOL RESULT]\ncode.run: status=error exit_code=1\n"
        'Header row: the table in "a.xlsx" has a title above it\nstdout:\n(empty)\n'
        "stderr (last lines):\nTraceback (most recent call last):\n"
        '  File "/work/main.py", line 9, in <module>\n    df["Khoan"]\n'
        "KeyError: 'Khoan'\nend of program output\n[/UNTRUSTED TOOL RESULT]"
    )
    step = {
        "tool": "code.run",
        "args": args,
        "state": "completed",
        "code_failed": True,
        "observation": observation,
    }
    note = repeat_note([step], "code.run", args)
    for part in (
        "line 9",
        "KeyError: 'Khoan'",
        "Header row:",
        "call code.run",
        "NOT RUN",
    ):
        assert part in note
    assert "end of program output" not in note
    # A program that ran well keeps the short note.
    fine = {**step, "code_failed": False, "observation": "code.run: status=completed"}
    assert "already ran in this turn" in repeat_note([fine], "code.run", args)


# --- K7: the results of formulas after an edit ------------------------------------------------


@pytest.mark.parametrize(
    ("share", "first"), [("0.00%", "40,53%"), ("General", "0,4053")]
)
def test_an_edited_sheet_shows_what_its_formulas_come_to(share, first):
    ops = [{"op": "set_cell", "sheet": "Chi phí", "cell": "D3", "formula": "=C3/$C$8"}]
    text = edit_plan_tool.sheet_now_text(ops, cost_sheet(share=share))
    head, rows = text.split("\nhàng 1: ")
    *rows, formulas = rows.split("\n")
    assert f"hàng 3: Điện | EVN | 1850000 | {first}" in rows
    assert rows[-1].startswith("hàng 8: Tổng cộng |  | 4565000")
    assert "nêu đúng số đó" in head
    # haitep-7: a formula beside each number was copied into every cell of the answer's table.
    assert not any("=" in row for row in rows)
    assert formulas == (
        "Công thức của các số trên, không chép vào bảng: C8: =SUM(C3:C7); "
        "D3 đến D7: =C3/$C$8 (tương tự ở mỗi hàng)"
    )


def test_only_a_formula_filled_down_is_told_for_several_cells():
    book = openpyxl.Workbook()
    for row in ([1, "=A1*2"], [2, "=A2*2"], [3, "=A3*3"], [4, None], [5, "=A5*3"]):
        book.active.append(row)
    told = edit_plan_tool.formulas_once(book.active, [(5, 2), (2, 2), (1, 2), (3, 2)])
    assert told == ("B1 đến B2: =A1*2 (tương tự ở mỗi hàng); B3: =A3*3; B5: =A5*3")


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        (0.000003, "0,000003"),
        (0.4053, "0,4053"),
        (1 / 3, "0,3333"),
        (0, "0"),
        (3e-17, "0"),
    ],
)
def test_a_small_result_is_not_shown_as_nothing(value, shown):
    assert edit_plan_tool.shown_result(value, "General") == shown


def test_a_formula_without_a_known_result_gets_no_number():
    book = openpyxl.Workbook()
    book.active.append([1, True, "=XLOOKUP(A1,A1:A1,A1:A1)", "=SUM(A1:B1)", "=A1/0"])
    book.active.append(["=TODAY()", "=A1+1"])
    text = edit_plan_tool.sheet_now_text(
        [{"op": "set_cell", "sheet": "Sheet", "cell": "B2", "formula": "=A1+1"}],
        saved(book),
    )
    assert "=XLOOKUP(A1,A1:A1,A1:A1) | =SUM(A1:B1) | =A1/0" in text
    assert "hàng 2: =TODAY() | 2 |" in text and text.endswith(": B2: =A1+1")
    assert "không tự tính" in text


def test_a_formula_written_into_a_sheet_is_seen():
    cell = {"op": "set_cell", "cell": "A1"}
    assert edit_plan_tool.writes_formula([{**cell, "formula": "=B1"}])
    assert edit_plan_tool.writes_formula([{"op": "append_row", "values": ["a", "=B1"]}])
    assert not edit_plan_tool.writes_formula([{**cell, "value": "a"}])


def test_a_table_typed_out_of_the_context_is_known():
    """Six rows were missing in the copy, and the count was taken from it (2027-01-02)."""
    rows = [f"NV{n:03},{9_000_000 + n * 70_000}" for n in range(1, 41)]
    table = ("luong.csv", "\n".join(["ma,luong", *rows]).encode())
    cells = [row.split(",") for row in rows[:14] + rows[20:]]
    typed = ", ".join(f"['{code}', {pay}]" for code, pay in cells)
    assert retyped_rows(f"data = [{typed}]\nprint(len(data))", [table]) == 34
    assert retyped_rows("import pandas as pd\npd.read_csv('luong.csv')", [table]) == 0
    # A few figures, or ones that were worked out, may be drawn as they are.
    assert retyped_rows("x = [9070000, 9140000, 9210000]", [table]) == 0
    worked = ", ".join(str(n * n * 1001) for n in range(1, 13))
    assert retyped_rows(f"x = [{worked}]", [table]) == 0
    (note,) = opening_note([table])
    assert 'pd.read_csv("luong.csv")' in note and "file.read_range" in note
    assert opening_note([("a.txt", b"x")]) == []


def test_a_list_the_user_typed_is_theirs():
    """A right program on ten numbers of the message was called untrusted (review)."""
    table = (
        "diem.csv",
        "\n".join(["stt,diem", *(f"{n},{n % 8 + 3}" for n in range(1, 41))]).encode(),
    )
    code = "print(sorted([7, 3, 9, 4, 8, 5, 6, 10, 2, 8, 7]))"
    assert retyped_rows(code, [table]) == 11
    said = "Chạy thử hàm sắp xếp với dãy 7, 3, 9, 4, 8, 5, 6, 10, 2, 8, 7"
    assert retyped_rows(code, [table], [said]) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("needed", [True, False])
async def test_typed_rows_are_told_only_when_the_message_needs_the_files(
    store, monkeypatch, needed
):
    async def must_read():
        return needed

    monkeypatch.setattr("apps.harness.code_tool.retyped_rows", lambda *given: 20)
    owner = uuid4()
    result = await run_code_tool(
        FakeRunner(outcome(opened=(), stdout=b"done")),
        store,
        owner,
        uuid4(),
        {"code": "print('done')"},
        inputs=months(store, owner),
        must_read=must_read,
    )
    assert (result.display.get("retyped") is not None) is needed
    assert "done" in result.text


def test_a_whole_column_typed_in_lacks_no_row():
    """A right chart of twelve months was drawn twice (third review)."""
    sales = [n * n % 97 * 1_000_000 + 7 for n in range(1, 31)]
    rows = ["thang,doanh_thu", *(f"Tháng {n},{v}" for n, v in enumerate(sales, 1))]
    table = ("doanh-thu.csv", "\n".join(rows).encode())
    assert retyped_rows(f"print(sum({sales}))", [table]) == 0
    assert retyped_rows(f"print(sum({sales[:-3]}))", [table]) == 27


def test_a_whole_column_beside_its_total_or_in_a_workbook_lacks_no_row():
    """A table with a last row "Tổng" had its chart drawn twice (fourth review)."""
    sales = [n * n % 97 * 1_000_000 + 7 for n in range(1, 13)]
    rows = [[f"Tháng {n}", v] for n, v in enumerate(sales, 1)] + [["Tổng", sum(sales)]]
    text = "\n".join(["thang,doanh_thu", *(f"{a},{b}" for a, b in rows)])
    book, out = openpyxl.Workbook(), io.BytesIO()
    for row in rows[:-1]:
        book.active.append(row)
    book.save(out)
    for table in (("a.csv", text.encode()), ("a.xlsx", out.getvalue())):
        assert retyped_rows(f"print(sum({sales}))", [table]) == 0
        assert retyped_rows(f"print(sum({sales[:-2]}))", [table]) == 10


def test_a_large_table_is_not_counted(monkeypatch):
    rows = "\n".join(["a,b", *(f"x{n},{n * n}" for n in range(1, 30))]).encode()
    code = f"print({[n * n for n in range(1, 20)]})"
    assert retyped_rows(code, [("a.csv", rows)]) == 19
    for limit in ("MOST_BYTES", "MOST_CELLS"):
        with monkeypatch.context() as patched:
            patched.setattr(program_files, limit, 20)
            assert retyped_rows(code, [("a.csv", rows)]) == 0
