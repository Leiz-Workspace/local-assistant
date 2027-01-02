"""ADR-230 §16: the asked edit runs or is not claimed; xlsx rows are outline rows."""

import asyncio
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from openpyxl import Workbook, load_workbook

from apps.harness import edit_plan_tool
from src.application.services.agent_loop import (
    EDIT_NUDGE,
    UNTRUE_DRAFT,
    EDIT_TOOL,
    AgentLoop,
    documents_due,
)
from src.application.services.edit_plan_contract import decode_edit_plan
from src.application.services.file_claim_guard import NOTICE_HEAD
from src.application.services.file_edit_intent import asks_edit
from src.application.services.file_turn_answer import (
    claims_edit_done,
    decide_guarded,
    repair_names,
    turn_facts,
)
from tests.test_agent_file_code import (  # noqa: F401
    CountingO3,
    FakeRunner,
    file_code_inputs,
    kept_of,
    registry_for,
    store,
    upload,
)

INPUT = "Sổ Kho Lũng Trà.xlsx"
COPY = "Sổ Kho Lũng Trà - bản sửa.xlsx"

# --- the user's own request --------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Trong file đính kèm, đổi giá trà sen thành 90.000 rồi lưu bản sửa.",
        "Chen một phiếu vào giữa, liền sau phiếu A-3.",
        "xoa slide lien he roi luu ban sua giup minh",
        "Sửa giúp mình dòng cuối thành “Hẹn gặp lại” được không?",
        "Delete the last slide and save a copy.",
    ],
)
def test_an_edit_request_is_recognised(text):
    assert asks_edit(text)


@pytest.mark.parametrize(
    "text",
    [
        "Tuyến nào được thêm nhiều chuyến nhất?",
        "Làm sao để sửa tiêu đề giúp mình nhé?",
        "Tóm tắt lịch của đội bóng trong file.",
        "Cho mình biết nội dung dòng “Xóa phiếu cũ”.",
        "",
        None,
    ],
)
def test_a_question_or_quoted_content_is_no_edit_request(text):
    assert not asks_edit(text)


# --- the answer --------------------------------------------------------------------------------


def facts(names=(), *, asked=True, inputs=(INPUT,), known=()):
    observations = []
    if names:
        observations = [
            SimpleNamespace(
                tool="file.edit_plan",
                state="completed",
                display={
                    "writes": True,
                    "files": [{"name": name, "state": "stored"} for name in names],
                },
            )
        ]
    return turn_facts(
        observations,
        file_layout=True,
        exit="final_text",
        upload_unchanged=True,
        inputs=inputs,
        known=known,
        edit_asked=asked,
    )


@pytest.mark.parametrize(
    "text",
    [
        "Mình đã sửa file theo yêu cầu:\n- Đã cập nhật ô giá thành **90.000**.",
        "Đã xóa slide “Liên hệ”. Bản sao đã được lưu.",
        "I have updated the price and saved a copy.",
    ],
)
def test_an_edit_that_never_ran_is_not_shown_as_done(text):
    assert claims_edit_done(text)
    shown = decide_guarded(text, facts())
    assert shown.policy == "replaced"
    assert shown.text.startswith(NOTICE_HEAD) and "chưa hoàn thành" in shown.text
    assert "90.000" not in shown.text


@pytest.mark.parametrize(
    "text",
    [
        "Bạn đã yêu cầu sửa giá, nhưng có hai dòng trà sen. Bạn muốn sửa dòng nào?",
        "Mình chưa sửa được vì tệp không có slide này.",
        "Trong tệp không có dòng “Đã cập nhật giá”.",
    ],
)
def test_an_honest_answer_without_an_edit_is_kept(text):
    shown = decide_guarded(text, facts())
    assert shown.policy == "appended" and shown.text.startswith(text)


def test_a_question_turn_is_never_replaced_for_an_edit_word():
    text = "Tuyến này đã được thêm 3 chuyến."
    assert decide_guarded(text, facts(asked=False)).text.startswith(text)


def test_a_misspelled_copy_name_is_corrected():
    wrong = COPY.replace("Lũng", "Lủng")
    shown = decide_guarded(f"Đã lưu bản sao “{wrong}”.", facts([COPY]))
    assert wrong not in shown.text and shown.text.startswith(
        f"Đã lưu bản sao “{COPY}”."
    )


@pytest.mark.parametrize(
    "written",
    [
        INPUT,
        "Sổ Kho Khác Hẳn - bản sửa.xlsx",
        COPY,
        "Sổ Kho Lũng Trà - bản sửa.docx.zip",
    ],
)
def test_other_names_are_left_alone(written):
    text = f"Xem {written} nhé."
    assert repair_names(text, facts([COPY])) == text


def test_a_known_name_close_to_the_copy_is_never_rewritten():
    turn = facts(["Kho 2.xlsx"], inputs=("Kho 1.xlsx",))
    text = "Dữ liệu lấy từ Kho 1.xlsx."
    assert repair_names(text, turn) == text


# --- the single nudge --------------------------------------------------------------------------

ASK = "Đổi giá trà sen thành 90.000 rồi lưu bản sửa."
CALL = [{"name": "file.edit_plan", "arguments": {"source": "kho.xlsx", "request": ASK}}]


class Recording(CountingO3):
    """Keeps a copy of the conversation each step saw."""

    def __init__(self, steps):
        super().__init__(steps)
        self.seen = []

    async def agent_call(self, conversation, **options):
        self.seen.append([dict(item) for item in conversation])
        return await super().agent_call(conversation, **options)


def edit_loop(
    store,  # noqa: F811
    monkeypatch,
    steps,
    ask=ASK,
    max_steps=6,
    file_edit=True,
):
    from src.application.services.tool_registry import ToolResult

    ran = []

    async def fake_run(*args, **options):
        ran.append(args[5])
        return ToolResult(
            "Đã lưu bản sao mới.",
            (),
            display={"writes": True, "files": [{"name": COPY, "state": "stored"}]},
        )

    monkeypatch.setattr(edit_plan_tool, "run_edit_plan", fake_run)
    owner = uuid4()
    kept = upload(store, owner, "kho.xlsx", b"PK book")
    inputs = file_code_inputs([], [UUID(kept["id"])], kept_of(store, owner)).inputs
    registry = registry_for(
        FakeRunner(), store, owner, inputs, file_edit=file_edit, file_latest=ask
    )
    model = Recording(steps)
    loop = AgentLoop(
        model,
        registry,
        max_steps=max_steps,
    )
    return loop, model, ran, [{"role": "user", "content": ask}]


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["Mình đã sửa xong.", "Tôi sẽ sửa như sau: ...", ""])
async def test_an_answer_without_the_call_is_asked_once_more(store, monkeypatch, first):  # noqa: F811
    loop, model, ran, messages = edit_loop(
        store, monkeypatch, [(first, []), ("", CALL), ("Đã lưu bản sao.", [])]
    )
    result = await loop.run(messages)
    assert len(ran) == 1 and result.answer == "Đã lưu bản sao."
    assert model.seen[1][-1] == {"role": "user", "content": EDIT_NUDGE}
    # A draft that says the edit is done is not read again: the answer would repeat it.
    draft = {"Mình đã sửa xong.": UNTRUE_DRAFT}.get(first, first)
    before = model.seen[1][-2]
    assert before["content"] == draft if first else before["role"] == "user"
    assert messages == [{"role": "user", "content": ASK}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "second",
    ["Có 3 loại trà, bạn muốn sửa loại nào?", "Chưa sửa được tệp.", "Tệp trống."],
)
async def test_a_second_answer_that_claims_no_edit_stands(store, monkeypatch, second):  # noqa: F811
    loop, model, ran, messages = edit_loop(
        store, monkeypatch, [("Đã sửa.", []), (second, [])]
    )
    result = await loop.run(messages)
    assert (model.calls, ran, result.answer) == (2, [], second)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "second",
    [
        "Đã sửa xong.",
        "Bạn muốn tôi sửa tệp nào?",
        "Tôi cần biết tên của tệp. Là tệp gì?",
    ],
)
async def test_the_host_runs_an_edit_the_model_skips(store, monkeypatch, second):  # noqa: F811
    """Reminded once, the model still said "Đã sửa" and no file was edited (ADR-230 §25)."""
    loop, model, ran, messages = edit_loop(
        store,
        monkeypatch,
        [("Đã sửa.", []), (second, []), ("Đã lưu bản sao.", [])],
    )
    result = await loop.run(messages)
    assert ran == [{"source": "kho.xlsx"}]
    assert (model.calls, result.answer) == (3, "Đã lưu bản sao.")
    assert second not in json.dumps(model.seen[2], ensure_ascii=False)


@pytest.mark.asyncio
async def test_a_wished_edit_runs_without_a_reminder(store, monkeypatch):  # noqa: F811
    """CORE said the message wants the file changed; the model asked for details (ADR-253)."""
    loop, model, ran, messages = edit_loop(
        store,
        monkeypatch,
        [("Tôi cần bạn cung cấp thêm thông tin.", []), ("Đã lưu bản sao.", [])],
    )
    loop.registry.edit_wished = True
    result = await loop.run(messages)
    assert ran == [{"source": "kho.xlsx"}]
    assert (model.calls, result.answer) == (2, "Đã lưu bản sao.")


@pytest.mark.asyncio
async def test_the_host_runs_no_edit_on_the_last_step(store, monkeypatch):  # noqa: F811
    loop, model, ran, messages = edit_loop(
        store, monkeypatch, [("Đã sửa.", []), ("Đã sửa xong.", [])], max_steps=2
    )
    result = await loop.run(messages)
    assert (model.calls, ran, result.answer) == (2, [], "Đã sửa xong.")


@pytest.mark.parametrize(
    ("names", "ask", "source"),
    [
        (("kho.xlsx",), "Đổi giá thành 9", "kho.xlsx"),
        (
            ("Kho 1.xlsx", "Kho 2.xlsx"),
            "Đổi giá trong Kho 2.xlsx thành 9",
            "Kho 2.xlsx",
        ),
        (("Kho 1.xlsx", "Kho 2.xlsx"), "Đổi giá thành 9", None),
        (("Kho 1.xlsx", "Kho 2.xlsx"), "Sửa Kho 1.xlsx và Kho 2.xlsx", None),
    ],
)
def test_the_host_edits_only_a_file_the_request_can_mean(store, names, ask, source):  # noqa: F811
    owner = uuid4()
    kept = [upload(store, owner, name, name.encode()) for name in names]
    inputs = file_code_inputs(
        [], [UUID(row["id"]) for row in kept], kept_of(store, owner)
    ).inputs
    registry = registry_for(
        FakeRunner(), store, owner, inputs, file_edit=True, file_latest=ask
    )
    assert registry.edit_source() == source


# --- the reminder to create a file --------------------------------------------------------------


@pytest.mark.parametrize(
    ("requested", "offered", "previous", "due"),
    [
        (["doc.create_docx"], {"calc", "doc.create_docx"}, set(), ["doc.create_docx"]),
        (["doc.create_docx"], {"doc.create_docx"}, {"web.search"}, ["doc.create_docx"]),
        (["doc.create_docx"], {"doc.create_docx"}, {"doc.create_docx"}, []),
        (["doc.create_docx"], {"calc"}, set(), []),
        # The edit or the program already stored a file (r9 dry run, FP-02).
        (["deck.create_pptx"], {"deck.create_pptx"}, {EDIT_TOOL}, []),
        (["deck.create_pptx"], {"deck.create_pptx"}, {"code.run"}, []),
        (["image.generate"], {"image.generate"}, set(), []),
        ([], {"calc"}, set(), []),
    ],
)
def test_a_document_is_due_until_one_was_tried(requested, offered, previous, due):
    assert documents_due(requested, offered, previous) == due


@pytest.mark.asyncio
async def test_no_nudge_after_the_edit_ran(store, monkeypatch):  # noqa: F811
    loop, model, ran, messages = edit_loop(
        store, monkeypatch, [("", CALL), ("Đã lưu bản sao.", [])]
    )
    await loop.run(messages)
    assert model.calls == 2 and len(ran) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options",
    [
        {"ask": "Giá trà sen là bao nhiêu?"},
        {"file_edit": False},
        {"max_steps": 1},
    ],
)
async def test_no_nudge_on_a_question_without_the_tool_or_on_the_last_step(
    store,  # noqa: F811
    monkeypatch,
    options,
):
    loop, model, ran, messages = edit_loop(
        store, monkeypatch, [("Trả lời.", [])], **options
    )
    result = await loop.run(messages)
    assert model.calls == 1 and result.answer == "Trả lời." and not ran


@pytest.mark.asyncio
async def test_cancel_between_the_nudge_and_the_next_step(store, monkeypatch):  # noqa: F811
    from src.application.services.agent_loop import AgentError

    loop, model, ran, messages = edit_loop(store, monkeypatch, [])
    cancel = asyncio.Event()

    async def answer_then_cancel(conversation, **options):
        model.calls += 1
        cancel.set()
        return "Đã sửa.", [], {}

    model.agent_call = answer_then_cancel
    with pytest.raises(AgentError) as error:
        await loop.run(messages, cancel=cancel)
    assert error.value.code == "agent_cancelled" and model.calls == 1 and not ran


# --- outline rows ------------------------------------------------------------------------------


def book(total=True):
    """Header, five priced rows (2-6) and a total in row 7."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Kho"
    sheet.append(["Mã", "Tên", "Giá"])
    for number in range(1, 6):
        sheet.append([f"M{number}", f"Trà {number}", number * 1000])
    if total:
        sheet.append(["Tổng", None, "=SUM(C2:C6)"])
    data = io.BytesIO()
    workbook.save(data)
    return data.getvalue()


def execute(tmp_path, ops, total=True, schema="edit-plan-v2"):
    """Run the real executor program on the book; return the edited sheet's rows."""
    decoded = decode_edit_plan(json.dumps({"schema": schema, "ops": ops}))
    (tmp_path / "kho.xlsx").write_bytes(book(total))
    (tmp_path / edit_plan_tool.PLAN_MOUNT).write_text(json.dumps({"ops": decoded}))
    program = edit_plan_tool.EXECUTOR_TEMPLATE % (edit_plan_tool.PLAN_MOUNT, "kho.xlsx")
    library = Path(edit_plan_tool.LIBRARY)
    before = set(tmp_path.iterdir())
    done = subprocess.run(
        [sys.executable, "-c", program.replace("/work/out/", f"{tmp_path}/")],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(library)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    made = [path for path in tmp_path.iterdir() if path not in before]
    made = [path for path in made if path.suffix == ".xlsx"] or [tmp_path / "kho.xlsx"]
    sheet = load_workbook(made[0])["Kho"]
    return [[cell.value for cell in row] for row in sheet.iter_rows()], sheet


NEW = ["M9", "Trà mới", 9000]


def insert(at, values=NEW):
    return {"op": "insert_row", "sheet": "Kho", "at": at, "values": values}


def cell(address, **fields):
    return {"op": "set_cell", "sheet": "Kho", "cell": address, **fields}


@pytest.mark.parametrize(
    "extra",
    [
        [],
        # The total by its outline row (r9 FX-05) and by its row after the insertion (dev).
        [cell("C7", formula="=SUM(C2:C7)")],
        [cell("C8", formula="=SUM(C2:C7)")],
        # The new row written once more, and the total's label.
        [cell("C7", value=9000), cell("A8", value="Tổng")],
    ],
)
def test_a_row_before_the_total_survives_a_rewrite_of_the_total(tmp_path, extra):
    rows, _ = execute(tmp_path, [insert(7), *extra])
    assert rows[6] == NEW and rows[7] == ["Tổng", None, "=SUM(C2:C7)"]
    assert len(rows) == 8


def test_later_rows_are_the_outline_rows(tmp_path):
    rows, _ = execute(
        tmp_path,
        [
            insert(3),
            insert(5, ["M10", "Trà khác", 100]),
            cell("C4", value=3333),
            cell("C2", value=1111),
        ],
    )
    assert [row[0] for row in rows] == [
        "Mã",
        "M1",
        "M9",
        "M2",
        "M3",
        "M10",
        "M4",
        "M5",
        "Tổng",
    ]
    assert rows[4][2] == 3333 and rows[1][2] == 1111
    assert rows[8][2] == "=SUM(C2:C8)"


def test_two_rows_at_one_place_keep_their_order(tmp_path):
    rows, _ = execute(tmp_path, [insert(4), insert(4, ["M10", "Trà khác", 100])])
    assert [row[0] for row in rows[2:6]] == ["M2", "M9", "M10", "M3"]


def test_append_above_a_total_moves_only_the_total(tmp_path):
    append = {"op": "append_row", "sheet": "Kho", "values": NEW}
    rows, _ = execute(
        tmp_path, [append, cell("B7", value="cả kho"), cell("C6", value=5555)]
    )
    assert rows[6] == NEW and rows[5][2] == 5555
    assert rows[7] == ["Tổng", "cả kho", "=SUM(C2:C7)"]


def test_append_below_a_list_moves_nothing(tmp_path):
    append = {"op": "append_row", "sheet": "Kho", "values": NEW}
    form = {"op": "number_format", "sheet": "Kho", "area": "C7:C7", "format": "0.00"}
    rows, sheet = execute(tmp_path, [append, form], total=False)
    assert rows[6] == NEW and sheet["C7"].number_format == "0.00" and len(rows) == 7


def test_an_area_moves_with_the_rows_above_it(tmp_path):
    form = {"op": "number_format", "sheet": "Kho", "area": "C5:C6", "format": "0.00"}
    _, sheet = execute(tmp_path, [insert(3), form])
    assert [sheet[f"C{row}"].number_format == "0.00" for row in range(4, 9)] == [
        False,
        False,
        True,
        True,
        False,
    ]


def test_v1_plans_and_plans_without_a_new_row_are_unchanged():
    ops = [insert(3), cell("C4", value=1)]
    v1 = decode_edit_plan(json.dumps({"schema": "edit-plan-v1", "ops": ops}))
    assert not any("outline" in op for op in v1)
    alone = [cell("C4", value=1), insert(3)]
    v2 = decode_edit_plan(json.dumps({"schema": "edit-plan-v2", "ops": alone}))
    assert not any("outline" in op for op in v2)


# --- text typed without diacritics -------------------------------------------------------------

OUTLINE = "[0] Lời chào\n[1] Giờ đón khách\n    ph1: Đi bộ: 25 phút\n[2] Gio don hang"


def test_a_quoted_title_without_diacritics_is_matched_to_the_file():
    request = "xoa slide 'Gio don khach', sua 'di bo: 25 phut' thanh 'di bo: 35 phut'"
    spelled = edit_plan_tool.file_spellings(request, OUTLINE)
    assert '"Gio don khach" trong tệp viết là "Giờ đón khách"' in spelled
    assert '"di bo: 25 phut" trong tệp viết là "Đi bộ: 25 phút"' in spelled
    assert "35 phut" not in spelled
    assert spelled in edit_plan_tool.planner_prompt("a.pptx", OUTLINE, request)


@pytest.mark.parametrize(
    "request_text",
    [
        "Xóa slide “Giờ đón khách”.",  # as the file writes it
        "xoa slide 'Khong co'",  # absent
        "xoa slide 'gio don'",  # two spellings in the file: the user's meaning is unclear
        "doi 'loi' ",  # too short to name a place
        "",
    ],
)
def test_no_spelling_note_without_one_clear_match(request_text):
    assert edit_plan_tool.file_spellings(request_text, OUTLINE) == ""


def test_the_total_row_and_kept_line_rules_reach_the_planner():
    sheet = edit_plan_tool.planner_prompt("a.xlsx", "[Kho]", "thêm dòng")
    assert "NGAY TRÊN dòng tổng" in sheet and "KHÔNG sửa ô tổng" in sheet
    assert "KHÔNG tìm riêng một con số" in edit_plan_tool.planner_prompt("a", "", "x")
    assert "bảo giữ" in edit_plan_tool.planner_prompt("a.docx", "[0] a", "xóa mục")


@pytest.mark.asyncio
async def test_a_question_to_the_user_ends_the_edits_of_the_turn(store, monkeypatch):  # noqa: F811
    loop, model, ran, messages = edit_loop(
        store, monkeypatch, [("", CALL), ("", CALL), ("Bạn chọn giúp tôi.", [])]
    )
    from src.application.services.tool_registry import ToolResult

    async def asks(*args, **options):
        ran.append(args[5])
        return ToolResult("CHƯA sửa gì", (), display={"question": "Dòng nào?"})

    monkeypatch.setattr(edit_plan_tool, "run_edit_plan", asks)
    await loop.run(messages)
    assert len(ran) == 1


@pytest.mark.asyncio
async def test_a_copy_knows_the_charts_drawn_in_it_also_after_a_restart(
    store,  # noqa: F811
    monkeypatch,
):
    """Kept per copy and read from the result, which a replayed step gives back."""
    from src.application.services.tool_registry import ToolResult

    loop, *_ = edit_loop(store, monkeypatch, [])
    given = []
    plans = [("kho.xlsx", "a.xlsx", [{"n": 1}]), ("a.xlsx", "b.xlsx", [])]

    async def replayed(name, function, *arguments, **options):
        given.append(options["charts"])
        source, copy, drawn = plans[len(given) - 1]
        files = [{"name": copy, "state": "stored"}]
        display = {"source": source, "files": files, "drawn": drawn}
        return ToolResult("Đã lưu.", (), display=display)

    registry = loop.registry
    monkeypatch.setattr(registry, "_make_once", replayed)
    execute = registry._edit_plan_spec().handler
    for source in ("kho.xlsx", "a.xlsx"):
        await execute({"source": source, "request": ASK})
    assert given == [(), [{"n": 1}]]
    assert registry.edit_charts["b.xlsx"] == [{"n": 1}]
    assert "kho.xlsx" not in registry.edit_charts
