"""ADR-230 §19: positions the user counts out, and charts. Software checks only."""

import asyncio
import dataclasses
import importlib.util
import io
import json
from types import SimpleNamespace
from pathlib import Path
from uuid import uuid4

import docx
import openpyxl
import pytest

from apps.harness import edit_plan_checks as checks
from apps.harness import edit_plan_tool
from src.application.services.agent_loop import (
    CHART_NUDGE,
    CODE_RETRY,
    COMPUTE_NUDGE,
    AgentLoop,
)
from src.application.services.code_intent import (
    CodeInput,
    chart_request,
    code_intent,
)
from src.application.services.file_turn_route import keeps_data_path
from src.application.services.tool_registry import (
    CREATE_TOOLS,
    CreationFlags,
    ToolRegistry,
)
from src.infrastructure.artifact_store import ArtifactStore
from tests.test_agent_file_code import FakeRunner, done
from tests.test_agent_create_tools import ReadyTools as CreateTools
from tests.test_code_run_tool import ReadyTools, Retrieval
from tests.test_edit_plan_wave5 import Recording
from tests.test_edit_plan_wave6 import deck, saved, shape_op

edit_plan_tool.use_library()


def notebook():
    """0 title, 1-4 bullets, 5 heading, 6-7 its lines, 8 a loose line after the section."""
    document = docx.Document()
    document.add_paragraph("Sổ buổi tập.")
    for text in ("Trang phục", "Nước uống", "Điểm danh", "Âm thanh"):
        document.add_paragraph(text, style="List Bullet")
    document.add_paragraph().add_run("Gửi xe").bold = True
    for text in ("Xe máy: bãi sau.", "Ô tô: ngoài đường.", "Giờ nghỉ: 22:00."):
        document.add_paragraph(text)
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


@pytest.fixture(scope="module")
def notebook_facts():
    return checks.read_facts("docx", notebook())


def notes(ops, facts, said):
    return checks.plan_notes(ops, facts, said, said)


@pytest.mark.parametrize(
    ("said", "end", "noted"),
    [
        ("Xóa mục “Gửi xe” (tiêu đề, cả hai dòng nội dung)", 8, True),
        ("Xóa mục “Gửi xe” (tiêu đề, cả hai dòng nội dung)", 7, False),
        ("Xóa mục “Gửi xe” (tiêu đề, cả hai dòng nội dung)", 6, True),
        ("xoa muc 'Gui xe' va 2 dong noi dung", 8, True),
        ("Delete the 'Gửi xe' section and both lines under it", 8, True),
        ("Xóa mục “Gửi xe”", 8, False),
        ("Xóa mục “Gửi xe” từ dòng nội dung đầu, sau dòng bên dưới", 8, False),
        ("Xóa mục “Gửi xe”, thêm hai dòng mới ở cuối", 8, False),
    ],
)
def test_a_stated_number_of_lines_bounds_the_section(notebook_facts, said, end, noted):
    """r8 FD-03: a loose line after the last section went with it."""
    found = notes(
        [{"op": "delete_block", "start": 5, "end": end}], notebook_facts, said
    )
    assert bool(found) is noted
    assert not found or "[5..7]" in found[0]
    # Deleting more than the user stated is refused if the planner insists; less is not.
    refused = checks.refused(
        [{"op": "delete_block", "start": 5, "end": end}], notebook_facts, said, said
    )
    assert refused is (noted and end > 7)


@pytest.mark.parametrize(
    ("said", "after", "noted"),
    [
        ("Dưới bullet thứ ba thêm một bullet nữa", 4, True),
        ("duoi bullet thu ba (diem danh) them mot bullet nua", 4, True),
        ("Dưới bullet thứ ba thêm một bullet nữa", 3, False),
        ("Add a bullet below the third bullet", 4, True),
        ("Thêm một bullet trước bullet thứ ba", 2, False),
        ("Thêm một bullet trước bullet thứ ba", 4, True),
        ("Thêm một bullet vào cuối danh sách", 4, False),
        ("Dưới bullet thứ chín thêm một bullet", 4, False),
        ("Đổi chỗ bullet thứ hai và bullet thứ ba", 4, False),
    ],
)
def test_a_counted_bullet_is_the_one_used(notebook_facts, said, after, noted):
    """r9 FL-06: the new line went below the fourth bullet instead of the third."""
    op = {"op": "add_paragraph_like", "src": {"block": 3}, "text": "x", "after": after}
    assert bool(notes([op], notebook_facts, said)) is noted


def test_a_counted_bullet_covers_rewrites_and_deletes(notebook_facts):
    said = "Sửa gạch đầu dòng thứ hai thành “Nước: tự mang”"
    op = {"op": "set_text", "where": {"block": 3}, "text": "Nước: tự mang"}
    assert notes([op], notebook_facts, said)
    assert notes([{**op, "where": {"block": 2}}], notebook_facts, said) == []
    said = "Xóa bullet thứ nhất"
    assert notes([{"op": "delete_block", "start": 2}], notebook_facts, said)
    assert notes([{"op": "delete_block", "start": 1}], notebook_facts, said) == []


@pytest.mark.parametrize(
    ("said", "end", "noted"),
    [
        ("Xóa mục “Gửi xe”, giữ lại dòng giờ nghỉ", 8, True),
        ("Xoa muc 'Gui xe' nhung giu lai dong gio nghi: 22", 8, True),
        ("Delete 'Gửi xe' but keep the line “Giờ nghỉ: 22:00.”", 8, True),
        ("Xóa mục “Gửi xe”, giữ lại dòng giờ nghỉ", 7, False),
        ("Xóa mục “Gửi xe” và cả dòng giờ nghỉ", 8, False),
        ("Xóa mục “Gửi xe”, giữ nguyên các phần khác", 8, False),
    ],
)
def test_a_line_the_user_keeps_is_never_deleted(notebook_facts, said, end, noted):
    """r8 FD-07: the plan deleted the one line the user asked to keep."""
    ops = [{"op": "delete_block", "start": 5, "end": end}]
    found = [
        note for note in notes(ops, notebook_facts, said) if "bảo giữ khối" in note
    ]
    assert bool(found) is noted
    assert checks.refused(ops, notebook_facts, said, said) is noted
    assert not found or "[8]" in found[0]


@pytest.mark.parametrize(
    ("said", "after", "noted"),
    [
        ("Thêm một dòng ngay dưới dòng tiêu đề “Gửi xe”", 7, True),
        ("Thêm một dòng ngay dưới dòng tiêu đề “Gửi xe”", 5, False),
        ("them mot dong ngay duoi dong 'Gui xe'", 7, True),
        ("Add a line right below the heading “Gửi xe”", 7, True),
        ("Thêm một dòng ngay trên dòng “Gửi xe”", 5, True),
        ("Thêm một dòng ngay trên dòng “Gửi xe”", 4, False),
        ("Thêm một dòng vào cuối mục “Gửi xe”", 7, False),
        ("Thêm một dòng ngay dưới mục “Gửi xe”", 7, False),
        ("Thêm một dòng ngay dưới dòng “Không có”", 7, False),
    ],
)
@pytest.mark.parametrize("copies", [False, True])
def test_a_line_goes_right_where_the_user_said(
    notebook_facts, said, after, noted, copies
):
    """r10 FD-05: the copy of a heading went to the end of the section, not its top."""
    op = {"op": "add_paragraph_like", "src": {"block": after}, "text": "Mới"}
    if copies:
        op = {"op": "copy_block", "start": 1, "after": after}
    found = [note for note in notes([op], notebook_facts, said) if "ngay" in note]
    assert bool(found) is noted
    assert checks.refused([op], notebook_facts, said, said) is noted


def test_blank_lines_beside_the_named_line_do_not_matter():
    facts = checks.FileFacts()
    facts.places.update({0: "Mở đầu", 1: "", 2: "Gửi xe", 3: "", 4: "Phí 5.000"})
    for said, fine, wrong in (
        ("Thêm dòng ngay dưới dòng “Gửi xe”", (2, 3), 4),
        ("Thêm dòng ngay trên dòng “Gửi xe”", (1, 0), 2),
    ):
        for after in (*fine, wrong):
            op = {"op": "copy_block", "start": 4, "after": after}
            assert bool(checks.misplaced_lines([op], facts, said)) is (after == wrong)


@pytest.mark.parametrize(
    ("said", "end"),
    [
        ("Xóa mục “Gửi xe” gồm tiêu đề và các dòng của nó", 6),
        ("Xóa mục “Gửi xe” và bảng bên dưới", 7),
    ],
)
def test_a_table_after_the_last_section_stays(monkeypatch, said, end):
    """r9 FU-03: the table after the last section was deleted with it."""
    document = docx.Document()
    for text, bold in (
        ("Quy tắc", False),
        ("Trả phòng", True),
        ("Trả chìa khóa.", False),
        ("Gửi xe", True),
        ("Xe máy: sân sau.", False),
        ("Ô tô: ngoài cổng.", False),
        ("Hỏi bảo vệ.", False),
    ):
        document.add_paragraph().add_run(text).bold = bold or None
    document.add_table(rows=1, cols=2)
    source = {"name": "a.docx", "suffix": "docx", "bytes": saved(document)}
    ops = [
        {"op": "delete_block", "start": 3, "end": 6},
        {"op": "delete_block", "start": 7, "end": 7},
    ]
    done, _ = second_look(monkeypatch, source, said, ops)
    assert checks.deleted_blocks(done) == set(range(3, end + 1))


def test_a_slide_the_user_keeps_is_never_deleted():
    facts = checks.read_facts("pptx", deck())
    ops = [{"op": "delete_slide", "at": 0}]
    said = "Xóa bớt một slide nhưng giữ slide “Vườn thử”"
    assert notes(ops, facts, said) and checks.refused(ops, facts, said, said)
    assert not checks.refused([{**ops[0], "at": 1}], facts, said, said)


@pytest.mark.parametrize(
    ("said", "noted"),
    [
        ("Sửa giá đã chốt của dòng GB-12 thành 62.000", True),
        ("Sửa giá GB-12 thành 62.000 và tính lại hoa hồng", False),
        ("Sửa giá GB-12 thành 62.000, hoa hồng thành 6.200", False),
        ("Sửa giá GB-12 thành 62.000 và sửa cả ô E3", False),
        ("Sửa giá GB-12 như đã chốt", False),
    ],
)
def test_a_cell_the_user_never_asked_for_is_noted(said, noted):
    """r8 FU-02: the plan also rewrote the commission beside the price."""
    cell = {"op": "set_cell", "sheet": "Kho", "cell": "D3", "value": 62000}
    ops = [cell, {**cell, "cell": "E3", "value": 6200}]
    found = notes(ops, checks.FileFacts(), said)
    assert bool(found) is noted and (not found or "E3" in found[0])
    assert notes([cell], checks.FileFacts(), said) == []


@pytest.mark.parametrize(
    ("said", "noted"),
    [
        ("Giá GB-12 là 62 nghìn, hoa hồng 6,2 nghìn", False),
        ("Giá GB-12 là 62.000, hoa hồng 6,2k", False),
        ("Giá GB-12 thành 62.000 như đã nói hôm qua", False),
        ("Giá GB-12 là 62 nghìn thôi", True),
    ],
)
def test_amounts_written_in_words_count_as_written(said, noted):
    cell = {"op": "set_cell", "sheet": "Kho", "cell": "D3", "value": 62000}
    ops = [cell, {**cell, "cell": "E3", "value": 6200}]
    assert bool(checks.unasked_cells(ops, said)) is noted


def second_look(monkeypatch, source, said, ops):
    """``checked_plan`` when the planner answers the notes with the same plan again."""
    raw = json.dumps({"schema": "edit-plan-v2", "ops": ops})

    async def ask(tools, request, resolved):
        return raw

    monkeypatch.setattr(edit_plan_tool, "ask_plan", ask)
    first = edit_plan_tool.decode_edit_plan(raw)
    return asyncio.run(
        edit_plan_tool.checked_plan(None, said, source, raw, first, said)
    )


def test_a_repeated_deletion_of_a_kept_line_is_dropped(monkeypatch):
    source = {"name": "a.docx", "suffix": "docx", "bytes": notebook()}
    said = "Xóa mục “Gửi xe”, giữ lại dòng giờ nghỉ"
    section = {"op": "delete_block", "start": 5, "end": 7}
    for ops in (
        [section, {"op": "delete_block", "start": 8, "end": 8}],
        [{**section, "end": 8}],
    ):
        done, corrected = second_look(monkeypatch, source, said, ops)
        assert corrected and [(op["start"], op["end"]) for op in done] == [(5, 7)]
    # The kept line inside the range: the host cannot tell what else to keep.
    keep = "Xóa mục “Gửi xe”, giữ lại dòng " + checks.read_facts(
        "docx", notebook()
    ).places[6].rstrip(".")
    with pytest.raises(edit_plan_tool.EditPlanError):
        second_look(monkeypatch, source, keep, [section])


def warehouse():
    book = openpyxl.Workbook()
    book.active.title = "Kho"
    for row in (["Mã", "Giá"], ["A", 1], ["B", 2], ["C", 3], ["Tổng", "=SUM(B2:B4)"]):
        book.active.append(row)
    return saved(book)


def test_a_row_put_in_the_wrong_place_twice_goes_above_the_total(monkeypatch):
    """r10 FX-05: one row too high, and the total written again over a data row."""
    source = {"name": "a.xlsx", "suffix": "xlsx", "bytes": warehouse()}
    row = {"op": "insert_row", "sheet": "Kho", "at": 4, "values": ["D", 4]}
    total = {"op": "set_cell", "sheet": "Kho", "cell": "B5", "formula": "=SUM(B2:B5)"}
    said = "Thêm dòng D ngay trên dòng Tổng, giá 4"
    done, corrected = second_look(monkeypatch, source, said, [row, total])
    assert corrected and [op["op"] for op in done] == ["append_row"]
    assert list(done[0]["values"]) == ["D", 4]


def test_text_written_over_itself_is_dropped(monkeypatch):
    """r10 FL-02: both slides were written again after the copy, titles in the bodies."""
    source = {"name": "a.pptx", "suffix": "pptx", "bytes": deck()}
    copy = {"op": "duplicate_slide", "from": 1}
    same = [
        {"op": "set_slide_text", "slide": 2, "lines": ["Liên hệ", "Gặp tổ trưởng"]},
        {"op": "set_slide_text", "slide": 1, "lines": ["Gặp tổ trưởng"]},
    ]
    done, corrected = second_look(
        monkeypatch, source, "Nhân đôi slide 2", [copy, *same]
    )
    assert not corrected and [op["op"] for op in done] == ["duplicate_slide"]
    changed = {"op": "set_slide_text", "slide": 2, "lines": ["Gặp tổ phó"]}
    asked = "Nhân đôi slide 2 rồi sửa bản sao thành Gặp tổ phó"
    done, _ = second_look(monkeypatch, source, asked, [copy, changed])
    assert [op["op"] for op in done] == ["duplicate_slide", "set_slide_text"]
    # A new text nobody asked for goes too (ADR-230 §22).
    done, _ = second_look(monkeypatch, source, "Nhân đôi slide 2", [copy, changed])
    assert [op["op"] for op in done] == ["duplicate_slide"]
    # A plan that is nothing but rewrites stays as it is: the host never empties a plan.
    done, _ = second_look(monkeypatch, source, "Sửa slide 2", [same[1]])
    assert len(done) == 1


def test_lines_in_a_new_order_are_not_a_rewrite():
    facts = checks.FileFacts({(0, "ph0"): "A", (0, "ph1"): "một\nhai"})
    op = {"op": "set_slide_text", "slide": 0, "lines": ["hai", "một"]}
    assert not checks.writes_same_text(op, [op], facts)
    assert checks.writes_same_text({**op, "lines": ["một\nhai"]}, [op], facts)
    shape = {"op": "set_shape_text", "slide": 0, "shape": "ph1", "text": "một\nhai"}
    assert checks.writes_same_text(shape, [shape], facts)
    assert not checks.writes_same_text({**shape, "text": "một"}, [shape], facts)


def test_a_repeated_extra_cell_is_dropped_and_the_answer_is_told(monkeypatch):
    source = {"name": "a.xlsx", "suffix": "xlsx", "bytes": b""}
    cell = {"op": "set_cell", "sheet": "Kho", "cell": "D3", "value": 62000}
    ops = [cell, {**cell, "cell": "E3", "value": 6200}]
    done, corrected = second_look(monkeypatch, source, "Sửa giá thành 62.000", ops)
    assert corrected and [op["cell"] for op in done] == ["D3"]
    told = edit_plan_tool.done_text(done, corrected)
    assert "D3" in told and "E3" not in told and "theo lời người dùng" in told
    told = edit_plan_tool.done_text([{"op": "delete_slide", "at": 1}], False)
    assert told == " Việc đã làm, ngoài ra không có việc nào khác: xóa slide (1 chỗ)."


def test_only_the_headings_were_deleted_and_the_rest_goes_too(monkeypatch):
    """r8 FD-07: headings deleted, their lines left, and a loose last line deleted."""
    document = docx.Document()
    for text, bold in (
        ("Quy tắc", False),
        ("Nhận phòng", True),
        ("Xuất trình giấy tờ.", False),
        ("Trả phòng", True),
        ("Trả chìa khóa.", False),
        ("Gửi xe", True),
        ("Xe máy: sân sau.", False),
        ("Giờ nghỉ: 22:00.", False),
        ("Cảm ơn khách.", False),
    ):
        document.add_paragraph().add_run(text).bold = bold or None
    source = {"name": "a.docx", "suffix": "docx", "bytes": saved(document)}
    said = "Xóa mục “Trả phòng” và “Gửi xe”, giữ lại dòng giờ nghỉ"
    ops = [{"op": "delete_block", "start": at, "end": at} for at in (3, 5, 8)]
    done, corrected = second_look(monkeypatch, source, said, ops)
    assert corrected
    assert checks.deleted_blocks(done) == {3, 4, 5, 6}
    # Only the heading line is asked for: the lines below it stay.
    line = "Xóa dòng tiêu đề “Trả phòng”"
    done, _ = second_look(monkeypatch, source, line, ops[:1])
    assert checks.deleted_blocks(done) == {3}


def test_a_plan_for_a_deletion_adds_nothing(monkeypatch):
    """r8 FU-03: the section was deleted and then written again."""
    source = {"name": "a.docx", "suffix": "docx", "bytes": notebook()}
    gone = {"op": "delete_block", "start": 1, "end": 1}
    back = {"op": "add_paragraph_like", "src": {"block": 2}, "text": "Trang phục"}
    for said in ("Gỡ bỏ dòng “Trang phục” rồi lưu bản sửa", "Delete “Trang phục”"):
        done, corrected = second_look(monkeypatch, source, said, [gone, back])
        assert corrected and [op["op"] for op in done] == ["delete_block"]
    for said in (
        "Xóa dòng “Trang phục” rồi thêm lại ở dưới",
        "Chuyển dòng “Trang phục” xuống dưới, bỏ chỗ cũ",
    ):
        done, corrected = second_look(monkeypatch, source, said, [gone, back])
        assert not corrected and len(done) == 2


@pytest.mark.parametrize(
    ("said", "noted", "settled"),
    [
        ("số “3.000” thành “4.000”; phần chữ tôi tự sửa sau", True, True),
        ("số “3.000” thành “4.000”", True, False),
        ("số “3.000” thành “4.000”, chữ “ba” thành “bốn”", False, False),
    ],
)
def test_a_change_stays_as_wide_as_asked(said, noted, settled):
    """r9 FU-05: the amount in words changed too, which the user kept for themselves."""
    op = {
        "op": "find_replace",
        "find": "Ứng trước 3.000 (ba nghìn)",
        "replace": "Ứng trước 4.000 (bốn nghìn)",
    }
    facts = checks.FileFacts({0: "Ứng trước 3.000 (ba nghìn) đồng"})
    assert bool(notes([op], facts, said)) is noted
    raw = json.dumps({"schema": "edit-plan-v2", "ops": [op]})
    (done,) = checks.plan_ops(checks.settled(raw, facts, said, said))
    assert (done["replace"] == "Ứng trước 4.000 (ba nghìn)") is settled
    exact = {**op, "replace": "Ứng trước 4.000 (ba nghìn)"}
    assert notes([exact], facts, said) == []


@pytest.mark.parametrize(
    ("said", "text", "noted"),
    [
        (
            'Add a last paragraph that says "The gate opens at 6."',
            "Cổng mở lúc 6 giờ.",
            1,
        ),
        (
            'Add a last paragraph that says "The gate opens at 6."',
            "The gate opens at 6.",
            0,
        ),
        ("Thêm dòng cuối 'Cong mo luc 6 gio'", "Cổng mở lúc 6 giờ.", 0),
        ("Thêm một dòng chào khách dưới dòng “Điểm danh”", "Xin chào.", 0),
        ("Dịch câu “Good morning all” sang tiếng Việt rồi thêm vào", "Chào cả nhà.", 0),
    ],
)
def test_a_quoted_new_line_is_written_as_quoted(
    notebook_facts, monkeypatch, said, text, noted
):
    """r10 FL-08: the quoted English sentence was written in Vietnamese."""
    op = {"op": "add_paragraph_like", "src": {"block": 8}, "text": text}
    assert len(notes([op], notebook_facts, said)) == noted
    source = {"name": "a.docx", "suffix": "docx", "bytes": notebook()}
    (done,), _ = second_look(monkeypatch, source, said, [op])
    assert done["text"] == ("The gate opens at 6." if noted else text)


def test_a_settled_change_keeps_the_users_capitals():
    said = "tên “anh Ba” thành “Chị Tư”, phần còn lại giữ nguyên"
    facts = checks.FileFacts({0: "Người nhận: anh Ba (thợ)"})
    op = {"op": "set_text", "where": {"block": 0}, "text": "Người nhận: Chị Tư (chủ)"}
    raw = json.dumps({"schema": "edit-plan-v2", "ops": [op]})
    (done,) = checks.plan_ops(checks.settled(raw, facts, said, said))
    assert done["text"] == "Người nhận: Chị Tư (thợ)"


def test_a_column_is_named_as_the_user_wrote_it():
    """r9 FX-02: a unit was added to the header."""
    op = {"op": "add_column", "sheet": "Kho", "header": "Giá tuần (đồng)"}
    said = "Thêm cột “Giá tuần” ngay sau cột “Giá”, tính cho mỗi dòng"
    assert checks.longer_header(op, said) == "Giá tuần"
    assert checks.longer_header({**op, "header": "Giá tuần"}, said) is None
    assert checks.longer_header(op, said + ", đơn vị đồng") is None
    raw = json.dumps({"schema": "edit-plan-v2", "ops": [op]})
    (done,) = checks.plan_ops(checks.settled(raw, checks.FileFacts(), said, said))
    assert done["header"] == "Giá tuần"


def test_the_agent_reads_how_the_file_spells_an_unaccented_name():
    outline = {"text": "[6] slide\n  'Trưng bày sắp tới'", "earlier": False}
    said = "bo slide 'Trung bay sap toi' ra khoi file"
    shown = edit_plan_tool.spelled_outline(outline, said)
    first, line = shown["text"].splitlines()[:2]
    assert "Trung bay sap toi" in line and "Trưng bày sắp tới" in line
    assert shown["text"].endswith(outline["text"]) and shown["earlier"] is False
    for same in ("bỏ slide 'Trưng bày sắp tới'", "bo slide 'Khac han'", "", None):
        assert edit_plan_tool.spelled_outline(outline, same) is outline
    assert edit_plan_tool.spelled_outline(None, said) is None


@pytest.mark.parametrize(
    ("rows", "line"),
    [
        ([["Mã", "Số"], ["A", 1], ["B", 2]], "row 1 is the header, 2 data rows"),
        (
            [["Mã", "Số"], ["A", 1], ["B", 2], ["Tổng", "=SUM(B2:B3)"]],
            "row 1 is the header, 2 data rows; row 4 is a total row",
        ),
        ([["Bảng kho"], ["Mã", "Số"], ["A", 1]], None),
        ([["A", 1], ["B", 2]], None),
        ([["Mã", "Số"]], None),
    ],
)
def test_the_host_outline_tells_header_from_data_rows(tmp_path, rows, line):
    """r9 FQ-01: asked how many rows a sheet lists, the model counted the header."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    from apps.harness.code_tool import OUTLINE_LINES, OUTLINE_PROGRAM

    book = openpyxl.Workbook()
    for row in rows:
        book.active.append(row)
    book.save(tmp_path / "kho.xlsx")
    lib = Path(__file__).resolve().parents[1] / "scripts" / "code_sandbox_lib"
    run = subprocess.run(
        [
            sys.executable,
            "-c",
            OUTLINE_PROGRAM.format(names=["kho.xlsx"], limit=OUTLINE_LINES),
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(lib)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert "rows=" in run.stdout and "(no outline" not in run.stdout
    assert ("is the header" in run.stdout) is (line is not None)
    assert line is None or f"{line}\n" in run.stdout


def test_two_lists_give_no_bullet_numbers():
    document = docx.Document()
    for style in ("List Bullet", "Normal", "List Bullet"):
        document.add_paragraph("dòng", style=style)
    out = io.BytesIO()
    document.save(out)
    assert checks.read_facts("docx", out.getvalue()).items == ()


@pytest.mark.parametrize(
    ("said", "slide", "noted"),
    [
        ("Ở slide 1, ghi Mở cửa Chủ nhật", 1, True),
        ("Ở slide 1, ghi Mở cửa Chủ nhật", 0, False),
        ("Ở slide thứ hai, ghi Mở cửa Chủ nhật", 1, False),
        ("On the second slide write Mở cửa Chủ nhật", 0, True),
        ("Ghi Mở cửa Chủ nhật như slide 1 và slide 2", 1, False),
        ("Lấy chữ của slide từ bản cũ: Mở cửa Chủ nhật", 1, False),
        ("Ở slide 9 ghi Mở cửa Chủ nhật", 1, False),
    ],
)
def test_the_user_counts_slides_from_one(said, slide, noted):
    facts = checks.read_facts("pptx", deck())
    found = notes([shape_op(slide)], facts, said)
    assert bool(found) is noted
    # A counted position asks the planner again; it never refuses the plan by itself.
    assert not checks.refused([shape_op(slide)], facts, said, said)


@pytest.mark.parametrize(
    ("text", "chart"),
    [
        ("Vẽ biểu đồ cột doanh thu theo tháng", True),
        ("ve bieu do cot doanh thu theo thang, ghi so tren cot", True),
        ("Draw a bar chart of the quantity", True),
        ("Biểu đồ là gì?", False),
        ("Đổi giá trà sen thành 90.000", False),
    ],
)
def test_a_chart_request_is_known_with_or_without_diacritics(text, chart):
    assert chart_request(text) is chart
    if chart:
        assert code_intent(text, data_attachments=1)
        assert keeps_data_path(text, data_attachments=1)


# --- the chart reminder -------------------------------------------------------------------


DRAW = "Vẽ biểu đồ cột số lượng từng sản phẩm từ file này"
RUN = [{"name": "code.run", "arguments": {"code": "print(1)", "files": ["inline-1"]}}]


@pytest.fixture
def store(tmp_path):
    opened = ArtifactStore(tmp_path / "state", free_reserve_bytes=0)
    yield opened
    opened.close()


def chart_loop(store, steps, ask=DRAW, inputs=True, max_steps=4, **tools):
    """An O3 loop that offers code.run on a data turn; the runner is a stub."""
    content = b"ten,so\nXeng,5\n"
    source = CodeInput("inline-1", "kho.csv", len(content), None, content)
    runner = FakeRunner()
    registry = ToolRegistry(
        tools.pop("chat", None) or ReadyTools(),
        uuid4(),
        retrieval=Retrieval(),
        store=store,
        code_runner=runner,
        code_requested=True,
        code_inputs=(source,) if inputs else (),
        **tools,
    )
    model = Recording(steps)
    loop = AgentLoop(
        model,
        registry,
        max_steps=max_steps,
    )
    return loop, model, runner, [{"role": "user", "content": ask}]


@pytest.mark.asyncio
@pytest.mark.parametrize("ask", [DRAW, "ve bieu do cot so luong tu file nay"])
async def test_a_chart_answered_in_words_is_asked_for_once(store, ask):
    loop, model, runner, messages = chart_loop(
        store, [("Tôi không vẽ được.", []), ("", RUN), ("Đã vẽ xong.", [])], ask
    )
    result = await loop.run(messages)
    assert len(runner.calls) == 1 and result.answer == "Đã vẽ xong."
    assert model.seen[1][-1] == {"role": "user", "content": CHART_NUDGE}


@pytest.mark.asyncio
async def test_a_second_answer_without_a_chart_stands(store):
    steps = [("Tệp không có số.", []), ("Tệp chỉ có chữ.", [])]
    loop, model, runner, messages = chart_loop(store, steps)
    result = await loop.run(messages)
    assert (model.calls, runner.calls, result.answer) == (2, [], "Tệp chỉ có chữ.")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("steps", "options"),
    [
        ([("", RUN), ("Đã vẽ.", [])], {}),
        ([("Trung vị là 5.", [])], {"ask": "Tính trung vị cột so"}),
        ([("Chưa có tệp.", [])], {"inputs": False}),
        ([("Không vẽ.", [])], {"max_steps": 1}),
    ],
    ids=["already-ran", "no-chart-asked", "no-data-file", "last-step"],
)
async def test_no_chart_reminder_when_it_is_not_due(store, steps, options):
    loop, model, runner, messages = chart_loop(store, steps, **options)
    await loop.run(messages)
    assert model.calls == len(steps)
    assert all(
        entry.get("content") != CHART_NUDGE for seen in model.seen for entry in seen
    )


def broken():
    return dataclasses.replace(
        done(b""), status="error", exit_code=1, stderr=b"No module named 'scipy'"
    )


RERUN = [{"name": "code.run", "arguments": {"code": "print(2)", "files": ["inline-1"]}}]
# A program whose figures stand in no file and in no message.
MADE_UP = [{"name": "code.run", "arguments": {"code": "x = [517, 233, 991]"}}]


@pytest.mark.asyncio
@pytest.mark.parametrize("ask", [DRAW, "Tính trung vị cột so"])
async def test_a_failed_program_may_run_once_more(store, ask):
    """The O3 loop never marked a failed run, so its correction was not offered."""
    steps = [("", RUN), ("", RERUN), ("", RUN), ("Xong.", [])]
    loop, model, runner, messages = chart_loop(store, steps, ask, max_steps=6)
    runner.results = [broken(), broken()]
    await loop.run(messages)
    assert [call[0] for call in runner.calls] == ["print(1)", "print(2)"]


@pytest.mark.asyncio
async def test_a_chart_claimed_after_a_failed_program_is_sent_back(store):
    steps = [("", RUN), ("Dưới đây là biểu đồ.", []), ("", RERUN), ("Đã vẽ.", [])]
    loop, model, runner, messages = chart_loop(store, steps, max_steps=6)
    runner.results = [broken()]
    result = await loop.run(messages)
    assert model.seen[2][-1] == {"role": "user", "content": CODE_RETRY}
    assert len(runner.calls) == 2 and result.answer == "Đã vẽ."


@pytest.mark.asyncio
async def test_figures_from_memory_after_a_failed_program_are_sent_back(store):
    """Trial 2026-12-31: the total was typed from memory once the program had failed."""
    steps = [("", RUN), ("Tổng là 135.630.000.", []), ("", RERUN), ("Tổng là 5.", [])]
    ask = "Tính tổng cột so"
    loop, model, runner, messages = chart_loop(store, steps, ask, max_steps=6)
    runner.results = [broken()]
    result = await loop.run(messages)
    assert model.seen[2][-1] == {"role": "user", "content": CODE_RETRY}
    assert len(runner.calls) == 2 and result.answer == "Tổng là 5."
    # Once a program ran, the draft with the wrong total no longer stands in the request.
    assert "135.630.000" not in str(model.seen[3])


@pytest.mark.asyncio
async def test_a_program_with_made_up_figures_may_be_followed_by_one_that_reads(store):
    """Trial 2026-12-31: figures the model typed were drawn as the user's data."""
    again = [{"name": "code.run", "arguments": {"code": "print(3)"}}]
    steps = [("", MADE_UP), ("", RERUN), ("", again), ("Xong.", [])]
    loop, model, runner, messages = chart_loop(store, steps, max_steps=6)
    unread = dataclasses.replace(done(b"998877\n"), opened=())
    failed = dataclasses.replace(broken(), opened=("kho.csv",))
    runner.results = [unread, failed]
    result = await loop.run(messages)
    assert "Figures not checked" in str(model.seen[1]) and "998877" in str(
        model.seen[1]
    )
    # A program that then fails still has the retry every failed program has.
    assert len(runner.calls) == 3 and result.answer == "Xong."
    # Without a program that reads, the answer stands and says which figures nobody checked.
    loop, model, runner, messages = chart_loop(store, [("", MADE_UP), ("Đã vẽ.", [])])
    runner.results = [unread]
    result = await loop.run(messages)
    assert result.answer.startswith("Đã vẽ.\n\n**Lưu ý:**")
    assert "517, 233, 991" in result.answer
    # The offer is made once: a second such program ends it.
    second = [{"name": "code.run", "arguments": {"code": "y = [612, 344, 875]"}}]
    steps = [("", MADE_UP), ("", second), ("", RERUN), ("Xong.", [])]
    loop, model, runner, messages = chart_loop(store, steps)
    runner.results = [unread, unread]
    result = await loop.run(messages)
    assert len(runner.calls) == 2 and "612, 344, 875" in result.answer


@pytest.mark.asyncio
@pytest.mark.parametrize("needed", [True, False, None])
async def test_a_calculation_that_needs_no_file_keeps_its_result(store, needed):
    """ "100 triệu, lãi 7%" was thrown away because the chat held a CSV of an earlier message."""
    asked = []

    async def files_check():
        asked.append(True)
        return needed

    steps = [("", MADE_UP), ("140255173", [])]
    loop, model, runner, messages = chart_loop(store, steps, "Tính lãi 7%")
    loop.registry.files_check = files_check
    runner.results = [dataclasses.replace(done(b"140255173\n"), opened=())] * 2
    result = await loop.run(messages)
    assert len(runner.calls) == len(asked) == 1
    assert "140255173" in str(model.seen[1])
    assert ("Figures not checked" in str(model.seen[1])) is bool(needed)
    assert result.answer.startswith("140255173")
    assert ("**Lưu ý:**" in result.answer) is bool(needed)


@pytest.mark.asyncio
async def test_the_same_failed_program_sent_again_reads_why_it_failed(store):
    """The model sent the program without its import three times, told only "already ran"."""
    steps = [("", RUN), ("", RUN), ("", RERUN), ("Xong.", [])]
    loop, model, runner, messages = chart_loop(store, steps, max_steps=6)
    failed = dataclasses.replace(
        broken(), stderr=b"Traceback:\n  line 4\nNameError: name 'sns' is not defined\n"
    )
    runner.results = [failed]
    result = await loop.run(messages)
    assert result.answer == "Xong."
    note = str(model.seen[2][-1])
    assert "NOT RUN" in note and "NameError: name 'sns'" in note and "line 4" in note


# --- labels in the sandbox ----------------------------------------------------------------


def worker():
    path = Path(__file__).parents[1] / "scripts" / "code_sandbox_worker.py"
    spec = importlib.util.spec_from_file_location("sandbox_worker_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("text", "value", "shown"),
    [
        ("120", 120, True),
        ("1.200", 1200, True),
        ("1,200", 1200, True),
        ("95,5%", 95.5, True),
        ("160 triệu", 160, True),
        ("95", 120, False),
        ("cao nhất", 120, False),
    ],
)
def test_a_label_is_read_in_either_notation(text, value, shown):
    assert worker().shows_value(text, value) is shown


@pytest.mark.parametrize(
    ("source", "names", "chosen"),
    [
        ("Nội quy.docx", ["Hợp tác xã - Nội quy.docx"], "Hợp tác xã - Nội quy.docx"),
        ("nội quy.docx", ["Hợp tác xã - Nội quy.docx"], "Hợp tác xã - Nội quy.docx"),
        ("Nội quy.docx", ["A - Nội quy.docx", "B - Nội quy.docx"], None),
        ("quy.xlsx", ["Hợp tác xã - Nội quy.docx"], None),
        ("uy.docx", ["Hợp tác xã - Nội quy.docx"], None),
        ("Khác.docx", ["Hợp tác xã - Nội quy.docx"], None),
    ],
)
def test_a_name_without_its_start_finds_its_one_file(source, names, chosen):
    """r9 FU-01: the agent dropped the start of a long name and the edit was refused."""
    inputs = [SimpleNamespace(name=name) for name in names]
    if chosen is None:
        with pytest.raises(ValueError):
            edit_plan_tool.edit_plan_args({"source": source}, inputs)
    else:
        assert edit_plan_tool.edit_plan_args({"source": source}, inputs)[0] == chosen


# --- figures read off a table by eye ---------------------------------------------------------


BY_EYE = "Lương: 13.400.000, 13.100.000, 14.400.000, 10.700.000, 14.100.000."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("steps", "lines", "told"),
    [
        ([(BY_EYE, []), ("", RUN), ("Xong.", [])], (), True),
        ([(BY_EYE, []), ("Vẫn vậy.", [])], (), True),
        # The host worked them out itself, or a program did.
        ([(BY_EYE, [])], (BY_EYE,), False),
        ([("", RUN), (BY_EYE, [])], (), False),
        ([("Có 14 người.", [])], (), False),
    ],
)
async def test_figures_read_by_eye_are_computed_once(store, steps, lines, told):
    ask = "Lương trung bình phòng Kho là bao nhiêu?"
    loop, model, runner, messages = chart_loop(store, steps, ask)
    loop.registry.table_lines = lines
    result = await loop.run(messages)
    assert model.calls == len(steps)
    assert result.answer.startswith(steps[-1][0])
    nudge = {"role": "user", "content": COMPUTE_NUDGE}

    assert any(nudge in seen for seen in model.seen) is told


@pytest.mark.asyncio
@pytest.mark.parametrize("known", ["no need of the files", "an earlier answer"])
async def test_right_figures_that_are_not_of_the_table_are_left_alone(store, known):
    """A loan worked out beside an old table was sent to a program on that table (review)."""
    loop, model, _, messages = chart_loop(store, [(BY_EYE, [])], "Tính lãi khoản vay")
    if known == "an earlier answer":
        loop.registry.conversation = ({"role": "assistant", "content": BY_EYE},)
    else:

        async def check():
            return False

        loop.registry.files_check = check
    result = await loop.run(messages)
    assert result.answer.startswith(BY_EYE) and model.calls == 1


@pytest.mark.asyncio
async def test_a_program_that_failed_after_the_reminder_runs_once_more(store):
    """The answer then named two people with the most days off; there is one (live)."""
    steps = [(BY_EYE, []), ("", RUN), (BY_EYE, []), ("", RERUN), ("Có 14 người.", [])]
    loop, model, runner, messages = chart_loop(
        store, steps, "Lương phòng Kho?", max_steps=6
    )
    runner.results = [broken()]
    result = await loop.run(messages)
    assert model.seen[1][-1] == {"role": "user", "content": COMPUTE_NUDGE}
    assert model.seen[3][-1] == {"role": "user", "content": CODE_RETRY}
    assert len(runner.calls) == 2 and result.answer == "Có 14 người."


@pytest.mark.asyncio
async def test_a_second_failure_after_the_reminder_is_the_last(store):
    steps = [(BY_EYE, []), ("", RUN), (BY_EYE, []), ("", RERUN), (BY_EYE, [])]
    loop, model, runner, messages = chart_loop(
        store, steps, "Lương phòng Kho?", max_steps=8
    )
    runner.results = [broken(), broken()]
    result = await loop.run(messages)
    assert len(runner.calls) == 2 and model.calls == 5
    assert result.answer.startswith(BY_EYE)


@pytest.mark.asyncio
async def test_no_program_is_asked_for_once_the_tool_is_spent(store):
    """The reminder ordered a call that the turn no longer offered (fourth review)."""
    steps = [(BY_EYE, []), ("", RUN), ("", RERUN), (BY_EYE, [])]
    loop, model, runner, messages = chart_loop(
        store, steps, "Lương phòng Kho?", max_steps=8
    )
    runner.results = [broken(), broken()]
    await loop.run(messages)
    assert len(runner.calls) == 2 and model.calls == 4


@pytest.mark.asyncio
async def test_the_file_is_asked_for_after_the_program(store):
    """The reminder to compute took the place of the one for the Word file (fourth review)."""
    ask = "Tạo file Word báo cáo lương trung bình từng phòng, chạy Python để tính cho đúng"
    steps = [
        (BY_EYE, []),
        ("", RUN),
        ("Lương trung bình là 5.", []),
        ("Không tạo.", []),
    ]
    loop, model, runner, messages = chart_loop(
        store,
        steps,
        ask,
        max_steps=8,
        chat=CreateTools(CREATE_TOOLS.values()),
        creation=CreationFlags(documents=True).for_request(ask),
    )
    await loop.run(messages)
    assert len(runner.calls) == 1
    assert "doc.create_docx" in model.seen[3][-1]["content"]
