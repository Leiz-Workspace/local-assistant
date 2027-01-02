"""Units the model adds to chart titles without any source (ADR-230 §21)."""

import asyncio
import io
from types import SimpleNamespace

import openpyxl
import pytest

from apps.harness import chart_units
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


def test_without_any_data_file_nothing_is_judged():
    code = HEAD + "ax.set_ylabel('Doanh thu (VNĐ)')"
    assert without_invented_units(code, [], ["Vẽ biểu đồ"]) == code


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


@pytest.mark.parametrize(
    ("answer", "kept"),
    [
        ("- Tháng 1: 120 triệu đồng", "- Tháng 1: 120"),
        ("**Tháng 2:** 95 triệu (thấp nhất)", "**Tháng 2:** 95 (thấp nhất)"),
        ("Từ 95 triệu lên 160 triệu, tăng", "Từ 95 lên 160, tăng"),
        ("Trục tung: Doanh thu (tính bằng triệu đồng)", "Trục tung: Doanh thu"),
        ("Tổng là 1.200 đồng.", "Tổng là 1.200."),
        ("Trung bình 128.8 triệu/tháng", "Trung bình 128.8/tháng"),
        ("Năm 2025 đồng thời tăng", "Năm 2025 đồng thời tăng"),
        ("Chênh 65 triệu đồng giữa hai tháng", "Chênh 65 giữa hai tháng"),
        ("Tháng 3 đồng loạt tăng", "Tháng 3 đồng loạt tăng"),
        ("3 triệu chứng, 5 tỷ lệ", "3 triệu chứng, 5 tỷ lệ"),
        ("`120 triệu`\n```\n120 triệu\n```", "`120 triệu`\n```\n120 triệu\n```"),
    ],
)
def test_amounts_in_the_answer_lose_an_invented_unit(answer, kept):
    assert chart_units.without_answer_units(answer) == kept


@pytest.mark.parametrize(
    ("name", "data", "said", "code", "none"),
    [
        ("a.csv", "thang,doanh_thu\n1,120", "Vẽ biểu đồ", "plt.plot(x)", True),
        ("a.csv", "thang,doanh_thu\n1,120", "Vẽ, đơn vị triệu đồng", "x", False),
        ("a.csv", "thang,doanh thu (triệu)\n1,120", "Vẽ biểu đồ", "x", False),
        ("Doanh thu triệu đồng.csv", "thang,dt\n1,120", "Vẽ biểu đồ", "x", False),
        ("a.csv", "thang,doanh_thu\n1,120", "Vẽ biểu đồ", "y = v / 1_000", False),
        ("a.png", "", "Vẽ biểu đồ", "x", False),
        ("a.csv", "thang,dt\n1,120", "Trích tự động, thêm dòng", "x", True),
        ("a.csv", "thang,dt\n1,120", "ve bieu do, don vi dong", "x", False),
    ],
)
def test_only_data_without_any_unit_counts(name, data, said, code, none):
    inputs = [(name, data.encode())]
    assert chart_units.states_no_money(code, inputs, (said,)) is none


def test_a_unit_the_user_typed_reaches_the_chart_of_a_data_turn(monkeypatch):
    """#316 passed no user words on a data turn, so a requested unit was removed."""
    from apps.harness import code_tool
    from src.application.services.tool_registry import ToolRegistry

    seen = {}

    async def run(*_, **options):
        seen.update(options)

    monkeypatch.setattr(code_tool, "run_code_tool", run)
    registry = object.__new__(ToolRegistry)
    registry.__dict__.update(
        code_runner=type("Runner", (), {"ready": True})(),
        store=object(),
        file_edit=False,
        file_code=False,
        tools=None,
        owner="o",
        run_id="r",
        code_inputs=(),
        code_user_texts=("ghi đơn vị triệu đồng",),
        code_typed=(),
        conversation=(),
        given=("a",),
    )
    asyncio.run(registry._code_spec().handler({}))
    assert seen["user_texts"] == ("ghi đơn vị triệu đồng",)


@pytest.mark.parametrize(
    ("header", "label", "money_unit"),
    [("doanh_thu", "Doanh thu", False), ("doanh thu (triệu đồng)", None, None)],
)
def test_a_program_that_copies_the_numbers_is_judged_by_the_turns_file(
    header, label, money_unit
):
    """The program lists no file; #316 then saw no data and removed even a true unit."""
    from apps.harness.code_tool import run_code_tool
    from src.application.services.code_intent import CodeInput

    ran = {}

    async def run(code, inputs, **_):
        ran["code"] = code
        return SimpleNamespace(
            status="completed",
            exit_code=0,
            elapsed_ms=1,
            stdout=b"",
            stderr=b"",
            stdout_truncated=False,
            stderr_truncated=False,
            files=(),
            files_skipped=0,
            output_code=None,
        )

    code = HEAD + "ax.bar([1], [120])\nax.set_ylabel('Doanh thu (triệu đồng)')"
    item = CodeInput(
        "inline-1", "a.csv", 20, content=f"thang,{header}\n1,120\n".encode()
    )
    result = asyncio.run(
        run_code_tool(
            SimpleNamespace(run=run),
            object(),
            "owner",
            "run",
            {"code": code},
            office=None,
            inputs=(item,),
            user_texts=("Vẽ biểu đồ doanh thu",),
        )
    )
    assert (f"set_ylabel('{label}')" in ran["code"]) if label else ran["code"] == code
    assert result.display.get("money_unit") is money_unit
