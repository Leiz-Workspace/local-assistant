"""ADR-230 §18: plan checks against the file, label formatting, and charts that are kept.

Software checks only: the planner is stubbed, so how often the model errs is not measured.
"""

import asyncio
import io
import json
from uuid import uuid4

import docx
import openpyxl
import pptx
import pytest

from apps.harness import edit_plan_checks as checks
from apps.harness import edit_plan_tool
from apps.harness.code_tool import named_inputs
from apps.harness.edit_plan_tool import EditPlanError
from src.application.services.code_intent import CodeInput
from src.application.services.edit_plan_contract import OfficePlanError
from src.infrastructure.code_sandbox import CodePolicy, run_code
from tests.code_run_support import make_minimal_venv, requires_sandbox

edit_plan_tool.use_library()
import aevra_office as ao  # noqa: E402

CHANGE = 'Đổi dòng "Mở cửa thứ Bảy" thành "Mở cửa Chủ nhật" trong file này'


def saved(document):
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def deck():
    shown = pptx.Presentation()
    for title, body in (
        ("Vườn thử", "Mở cửa thứ Bảy"),
        ("Liên hệ", "Gặp tổ trưởng"),
    ):
        slide = shown.slides.add_slide(shown.slide_layouts[1])
        slide.shapes.title.text, slide.placeholders[1].text = title, body
    return saved(shown)


def rules():
    """Bold body lines as headings: 1 Vào bếp (1-2), Dọn dẹp (3-5), Nhận quà (6-)."""
    document = docx.Document()
    for text, bold in (
        ("Áp dụng cho mọi người.", False),
        ("Vào bếp", True),
        ("Rửa tay trước.", False),
        ("Dọn dẹp", True),
        ("Lau bàn.", False),
        ("Khóa van gas hai lần.", False),
        ("Nhận quà góp", True),
        ("Ghi vào sổ xanh.", False),
        ("Cảm ơn các bạn.", False),
    ):
        document.add_paragraph().add_run(text).bold = bold or None
    return saved(document)


def shape_op(slide):
    return {
        "op": "set_shape_text",
        "slide": slide,
        "shape": "ph1",
        "text": "Mở cửa Chủ nhật",
    }


def plan(*ops):
    return json.dumps(
        {"schema": "edit-plan-v2", "ops": list(ops)}, ensure_ascii=False
    ).encode()


# --- the checks ---------------------------------------------------------------------------


def test_a_rewrite_of_the_wrong_slide_is_noted_and_the_right_one_is_not():
    facts = checks.read_facts("pptx", deck())
    (note,) = checks.plan_notes([shape_op(1)], facts, CHANGE)
    assert "slide [1] ph1" in note and "slide [0] ph1" in note
    assert "Gặp tổ trưởng" not in note and "Mở cửa" not in note
    assert checks.plan_notes([shape_op(0)], facts, CHANGE) == []


def test_an_ambiguous_request_or_another_applied_change_gives_no_note():
    facts = checks.read_facts("pptx", deck())
    for words in ("", "Đổi slide 2 thành Mở cửa Chủ nhật", CHANGE.replace("Bảy", "Tư")):
        assert checks.plan_notes([shape_op(1)], facts, words) == []
    also = CHANGE + ' và ghi "Mở cửa Chủ nhật" ở slide 2'
    assert checks.plan_notes([shape_op(0), shape_op(1)], facts, also) == []
    replace = {"op": "find_replace", "find": "thứ Bảy", "replace": "Chủ nhật"}
    assert checks.plan_notes([replace, shape_op(1)], facts, also) == []


@pytest.mark.parametrize(
    "words",
    [
        'Dòng "Gặp tổ trưởng" ở slide "Liên hệ" thành "Mở cửa Chủ nhật"',
        'Slide "Vườn thử": dòng dưới tiêu đề "Liên hệ" thành "Mở cửa Chủ nhật"',
    ],
    ids=["line-then-slide", "below-a-title"],
)
def test_a_quoted_slide_title_is_a_place_not_the_text_to_change(words):
    """r10 FU-06: the correct plan of such a request must not be questioned."""
    facts = checks.read_facts("pptx", deck())
    assert checks.plan_notes([shape_op(1)], facts, words) == []


@pytest.mark.parametrize(
    ("said", "noted"),
    [
        ("Bỏ slide “Vườn thử” khỏi bộ slide", True),
        ("bo slide 'Vuon thu' ra khoi file", True),
        ("delete the slide titled 'Vườn thử'", True),
        ("Xóa slide sau slide “Vườn thử”", False),
        ("Xóa slide 2, giữ “Vườn thử”", False),
        ("Xóa slide “Liên hệ” và slide “Vườn thử”", False),
        ("Xóa slide thứ hai", False),
        ("", False),
    ],
)
def test_deleting_another_slide_than_the_named_one_is_noted(said, noted):
    """r9 FL-03: the agent's request named another slide than the user did."""
    facts = checks.read_facts("pptx", deck())
    ops = [{"op": "delete_slide", "at": 1}]
    assert bool(checks.plan_notes(ops, facts, said, said)) is noted
    assert checks.refused(ops, facts, said, said) is noted
    assert (
        checks.plan_notes([{**ops[0], "at": 0}], facts, said, said) == [] or not noted
    )


def test_a_rewrite_of_the_wrong_cell_or_block_is_noted():
    book = openpyxl.Workbook()
    book.active.title = "Kho"
    for row in (["Hàng"], ["Xẻng"], ["Chậu"]):
        book.active.append(row)
    facts = checks.read_facts("xlsx", saved(book))
    words = 'Đổi "Xẻng" thành "Cuốc"'
    wrong = {"op": "set_cell", "sheet": "Kho", "cell": "A3", "value": "Cuốc"}
    assert len(checks.plan_notes([wrong], facts, words)) == 1
    assert checks.plan_notes([{**wrong, "cell": "a2"}], facts, words) == []
    facts = checks.read_facts("docx", rules())
    words = "Sửa “Lau bàn.” thành “Lau bàn ghế.”"
    wrong = {"op": "set_text", "where": {"block": 5}, "text": "Lau bàn ghế."}
    assert len(checks.plan_notes([wrong], facts, words)) == 1
    assert checks.plan_notes([{**wrong, "where": {"block": 4}}], facts, words) == []


@pytest.mark.parametrize(
    ("words", "at", "noted"),
    [
        ("Thêm dòng ngay phía trên dòng Tổng", 3, True),
        ("Thêm dòng ngay phía trên dòng Tổng", 4, False),
        ("Them dong ngay tren dong tong", 3, True),
        ("Insert a row right above the total row", 3, True),
        ("Chèn dòng trên dòng Chậu", 3, False),
    ],
)
def test_a_row_asked_for_above_the_total_is_put_there(words, at, noted):
    """FX-05: the row went above the last data row instead."""
    book = openpyxl.Workbook()
    book.active.title = "Kho"
    for row in (["Hàng", "Số"], ["Xẻng", 2], ["Chậu", 3], ["Tổng", "=SUM(B2:B3)"]):
        book.active.append(row)
    facts = checks.read_facts("xlsx", saved(book))
    op = {"op": "insert_row", "sheet": "Kho", "at": at, "values": ["Bình", 1]}
    notes = checks.plan_notes([op], facts, words)
    assert bool(notes) is noted and (not notes or "row 4" in notes[0])
    assert checks.plan_notes([op, op], facts, words) == []


def test_bold_lines_are_sections_and_the_last_one_has_no_stated_end():
    facts = checks.read_facts("docx", rules())
    assert [span[:2] for span in facts.sections] == [(1, 2), (3, 5), (6, None)]
    line = checks.section_lines(facts)
    assert "[1..2], [3..5], [6..]" in line and "Dọn dẹp" not in line


def test_a_section_ends_at_the_next_heading_of_its_level():
    assert checks.sections_of([1, None, 2, None, 2, None, 1, None]) == [
        (0, 5),
        (2, 3),
        (4, 5),
        (6, None),
    ]


@pytest.mark.parametrize(
    ("end", "words", "noted"),
    [
        (4, "Bỏ mục “Dọn dẹp” cùng mọi dòng trong đó", True),
        (5, "Bỏ mục “Dọn dẹp” cùng mọi dòng trong đó", False),
        (4, "Bỏ mục “Dọn dẹp”, giữ dòng Khóa van gas hai lần", False),
        (4, "Xóa hai dòng 3 và 4", False),
    ],
    ids=["short", "whole", "kept-by-user", "no-section-named"],
)
def test_a_section_deleted_short_of_its_last_line(end, words, noted):
    facts = checks.read_facts("docx", rules())
    ops = [{"op": "delete_block", "start": 3, "end": end}]
    notes = checks.plan_notes(ops, facts, words)
    assert bool(notes) is noted
    assert not notes or ("[5]" in notes[0] and "Khóa van" not in notes[0])


def test_the_last_section_never_claims_the_loose_lines_after_it():
    facts = checks.read_facts("docx", rules())
    ops = [{"op": "delete_block", "start": 6, "end": 7}]
    assert checks.plan_notes(ops, facts, "Bỏ mục “Nhận quà góp”") == []


# --- the second look ----------------------------------------------------------------------


def checked(monkeypatch, first, *answers):
    """Run ``checked_plan`` on the deck; ``answers`` are the planner's next replies."""
    asked = []

    async def ask(tools, request, resolved):
        asked.append(request)
        reply = answers[len(asked) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(edit_plan_tool, "ask_plan", ask)
    source = {"name": "a.pptx", "suffix": "pptx", "bytes": deck()}
    raw = plan(first)
    ops = edit_plan_tool.decode_edit_plan(raw)
    result, corrected = asyncio.run(
        edit_plan_tool.checked_plan(None, CHANGE, source, raw, ops)
    )
    assert corrected is bool(asked)
    return result, asked


def test_a_correct_plan_is_not_asked_again(monkeypatch):
    (op,), asked = checked(monkeypatch, shape_op(0))
    assert op["slide"] == 0 and asked == []


def test_a_wrong_place_is_asked_once_more_and_the_better_plan_runs(monkeypatch):
    (op,), asked = checked(monkeypatch, shape_op(1), plan(shape_op(0)))
    assert op["slide"] == 0
    assert len(asked) == 1 and asked[0].startswith(CHANGE)


@pytest.mark.parametrize(
    "reply",
    [plan(shape_op(1)), b"not json", EditPlanError("plan_timeout", 504)],
    ids=["still-wrong", "invalid", "timeout"],
)
def test_a_rewrite_of_the_wrong_place_is_refused(monkeypatch, reply):
    with pytest.raises(EditPlanError) as error:
        checked(monkeypatch, shape_op(1), reply)
    assert error.value.code == "plan_target_mismatch"


def test_an_unreadable_file_has_no_facts_and_no_notes():
    source = {"name": "a.pptx", "suffix": "pptx", "bytes": b"broken"}
    facts = asyncio.run(edit_plan_tool.facts_of(source))
    assert facts.places == {} and checks.plan_notes([shape_op(1)], facts, CHANGE) == []


def test_the_planner_outline_of_a_word_file_states_the_sections():
    source = {"name": "a.docx", "suffix": "docx", "bytes": rules()}
    assert "[3..5]" in asyncio.run(edit_plan_tool.outline_of(source))


def test_a_formula_written_as_a_value_is_a_formula():
    cell = {"op": "set_cell", "sheet": "Kho", "cell": "D12"}
    (op,) = edit_plan_tool.decode_edit_plan(plan({**cell, "value": "=SUM(D2:D11)"}))
    assert op["formula"] == "=SUM(D2:D11)" and "value" not in op
    (op,) = edit_plan_tool.decode_edit_plan(plan({**cell, "value": "Hàng đặt"}))
    assert op["value"] == "Hàng đặt" and "formula" not in op
    with pytest.raises(OfficePlanError):
        edit_plan_tool.decode_edit_plan(plan({**cell, "value": "=" + "A" * 2000}))


# --- label formatting ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("old", "new", "runs"),
    [
        (
            "Chìa khóa: treo sau cửa.",
            "Chìa dự phòng: treo sau cửa.",
            ["Chìa dự phòng: ", "treo sau cửa."],
        ),
        (
            "Chìa khóa: treo sau cửa.",
            "Chìa khóa: để ở bếp.",
            ["Chìa khóa: ", "để ở bếp."],
        ),
        ("khóa: treo", "khóa: luôn treo", ["Chìa khóa: ", "luôn treo sau cửa."]),
    ],
    ids=["label", "content", "inserted-word"],
)
def test_a_change_across_a_bold_label_keeps_both_formats(old, new, runs):
    document = docx.Document()
    paragraph = document.add_paragraph()
    paragraph.add_run("Chìa khóa: ").bold = True
    paragraph.add_run("treo sau cửa.")
    assert ao.replace_text(document, old, new) == 1
    assert "".join(run.text for run in paragraph.runs) == "".join(runs)
    assert [run.bold for run in paragraph.runs] == [True, None]
    assert paragraph.runs[0].text.startswith("Chìa")
    assert paragraph.runs[1].text.endswith(runs[1][-6:])


# --- charts -------------------------------------------------------------------------------


def sandboxed(tmp_path, code, inputs=()):
    import threading

    venv = make_minimal_venv(tmp_path)
    return run_code(CodePolicy(), venv, code, inputs, threading.Event())


def test_a_program_that_names_an_input_by_id_or_without_listing_it_gets_it():
    first = CodeInput(str(uuid4()), "Doanh thu.csv", 5, uuid4())
    other = CodeInput(str(uuid4()), "khac.csv", 5, uuid4())
    inputs = (first, other)
    for text in (first.id, f"/work/in/{first.id}", f"/work/in/{first.id}.csv"):
        code, chosen = named_inputs(f"open('{text}')", (), inputs)
        assert code == "open('/work/in/Doanh thu.csv')" and chosen == (first.id,)
    code = "open('Doanh thu.csv')"
    assert named_inputs(code, (), inputs) == (code, (first.id,))
    assert named_inputs("print(1)", (other.id,), inputs) == ("print(1)", (other.id,))


@requires_sandbox
def test_a_program_opens_an_input_and_keeps_a_file_by_plain_names(tmp_path):
    code = (
        "text = open('data.csv').read()\n"
        "open('sum.txt', 'w').write(str(len(text)))\n"
        "print(text == open('/work/in/data.csv').read())\n"
    )
    result = sandboxed(tmp_path, code, [("data.csv", b"a,b\n1,2\n")])
    assert (result.status, result.stdout) == ("completed", b"True\n"), result.stderr
    assert result.files == (("sum.txt", b"8"),)


@requires_sandbox
def test_the_program_and_its_inputs_are_never_outputs(tmp_path):
    result = sandboxed(tmp_path, "print(1)", [("data.csv", b"a\n")])
    assert result.files == () and result.files_skipped == 0


FAKE_PYPLOT = """
import sys, types
plot = types.ModuleType("matplotlib.pyplot")
class Figure:
    def savefig(self, path, **options):
        open(path, "wb").write(b"\\x89PNG" )
plot.get_fignums = lambda: [1, 2]
plot.figure = lambda number: Figure()
sys.modules["matplotlib.pyplot"] = plot
"""


@requires_sandbox
@pytest.mark.parametrize(
    ("tail", "names"),
    [
        ("", ["bieu-do-2.png", "bieu-do.png"]),
        ("open('/work/out/a.png', 'wb').write(b'x')", ["a.png"]),
        ("open('a.png', 'wb').write(b'x')", ["a.png"]),
        ("raise SystemExit(1)", []),
    ],
    ids=["never-saved", "saved", "saved-by-plain-name", "failed"],
)
def test_open_figures_are_kept_only_when_a_clean_run_saved_nothing(
    tmp_path, tail, names
):
    result = sandboxed(tmp_path, FAKE_PYPLOT + tail)
    assert [name for name, _ in result.files] == names, result.stderr
