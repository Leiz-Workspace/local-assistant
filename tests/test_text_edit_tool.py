"""ADR-252 §2.5: a text or code file comes back changed, under its own name and type.

Software checks only: the planner is stubbed, so the quality of its plans is not measured here.
"""

import json
import os
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from apps.harness import code_tool, edit_plan_tool, request_intent, routes
from apps.harness import text_edit_tool as tool
from src.application.services.code_intent import (
    CodeInput,
    file_code_inputs,
    file_suffix,
)
from src.infrastructure import generated_output
from src.infrastructure.generated_output import GeneratedOutputError, verify_text_copy
from tests.test_agent_create_tools import agent_client, answer, call
from tests.test_agent_file_code import (
    FakeRunner,
    Recorder,
    content_frames,
    kept_of,
    registry_for,
    store,
    turn,
    upload,
)

__all__ = ["store"]

CODE = "def net(gross):\n    return gross - tax\n\n\nprint(net(10))\n"
FIXED = "def net(gross, tax=0):\n    return gross - tax\n\n\nprint(net(10))\n"
EDIT = {"find": "def net(gross):", "replace": "def net(gross, tax=0):", "all": False}


def plan(*edits):
    return json.dumps({"edits": list(edits)}, ensure_ascii=False)


class Planner:
    """The harness inference: one scripted plan per question, the requests kept."""

    def __init__(self, *plans):
        self.plans, self.asked = list(plans), []

    async def plan(self, messages, *, schema, evidence=(), **options):
        self.asked.append((messages[0]["content"], evidence))
        return self.plans.pop(0), {}


def tools_with(planner):
    state = SimpleNamespace(product_harness=SimpleNamespace(inference=planner))
    return SimpleNamespace(app=SimpleNamespace(state=state))


@pytest.fixture
def plain_checks(monkeypatch):
    """Output checks without the sandboxed sniff; what they were asked is kept."""
    seen = []

    def sniff(content, suffix, reading=False):
        seen.append((suffix, reading))

    monkeypatch.setattr(generated_output, "sniff", sniff)
    return seen


async def edit_file(store, planner, name, content, *, said="Sửa lỗi trong tệp"):
    owner = uuid4()
    kept = upload(store, owner, name, content)
    (chosen,) = file_code_inputs(
        [], [UUID(kept["id"])], kept_of(store, owner), code_files=True
    ).inputs
    result = await tool.run_text_edit(
        tools_with(planner),
        store,
        owner,
        uuid4(),
        chosen,
        "",
        office=None,
        user_texts=(said,),
        known=(),
        outputs=(),
    )
    assert all(row["edited_from"] == kept["id"] for row in result.artifacts)
    made = [
        (row["name"], store.open(owner, UUID(row["id"]), "artifacts")[1].read())
        for row in result.artifacts
    ]
    return result, made


# --- the replacements -----------------------------------------------------------------------------


def test_replacements_are_placed_on_the_text_as_it_was():
    edits = [("a", "b", False), ("b", "a", False)]
    assert tool.apply_edits("a-b", edits) == "b-a"
    assert tool.apply_edits("x x y", [("x", "z", True)]) == "z z y"
    assert tool.apply_edits("một\nhai\n", [("hai\n", "", False)]) == "một\n"


@pytest.mark.parametrize(
    "edits",
    [
        [("nope", "x", False)],
        [("x", "y", False)],
        [("x x", "a", False), ("x y", "b", False)],
        [("y", "y", False)],
    ],
    ids=["missing", "two-places", "overlap", "no-change"],
)
def test_a_plan_that_does_not_fit_the_file_is_refused(edits):
    with pytest.raises(tool.TextEditError):
        tool.apply_edits("x x y", edits)


@pytest.mark.parametrize(
    "raw", ["", "[]", "{}", '{"edits": []}', '{"edits": [{"find": ""}]}', "null"]
)
def test_a_broken_plan_is_refused(raw):
    with pytest.raises(tool.TextEditError):
        tool.decode_edits(raw)


def test_the_host_reads_a_line_the_user_names_by_number():
    shown = tool.named_lines("Sửa dòng 2 và dong 9", "một\nhai\nba")
    assert 'dòng 2: "hai"' in shown and "9" not in shown
    assert tool.named_lines("Sửa lỗi", "một") == ""


# --- one edit ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_code_file_comes_back_changed_with_its_name_and_type(
    store,  # noqa: F811
    plain_checks,
):
    planner = Planner(plan(EDIT))
    result, made = await edit_file(store, planner, "tinh_luong.py", CODE.encode())
    assert made == [("tinh_luong - bản sửa.py", FIXED.encode())]
    assert plain_checks == [("py", True)]
    ((asked, evidence),) = planner.asked
    # The file is data beside the request, never part of the instruction.
    assert "Sửa lỗi trong tệp" in asked and "def net" not in asked
    assert CODE in evidence[0].decode()
    assert "+def net(gross, tax=0):" in result.text
    assert result.display["files"][0]["state"] == "stored"


@pytest.mark.asyncio
async def test_line_ends_and_the_byte_order_mark_stay(store, plain_checks):  # noqa: F811
    source = b"\xef\xbb\xbfgi\xc3\xa1: 5\r\nsl: 2\r\n"
    edit = {"find": "sl: 2\n", "replace": "sl: 3\nghi chú: x\n", "all": False}
    _, made = await edit_file(store, Planner(plan(edit)), "a.txt", source)
    assert made[0][1] == "\ufeffgiá: 5\r\nsl: 3\r\nghi chú: x\r\n".encode()


@pytest.mark.asyncio
async def test_a_plan_that_misses_goes_back_once_with_the_reason(store, plain_checks):  # noqa: F811
    wrong = {**EDIT, "find": "def pay(gross):"}
    planner = Planner(plan(wrong), plan(EDIT))
    _, made = await edit_file(store, planner, "a.py", CODE.encode())
    assert made[0][1] == FIXED.encode()
    assert "không có trong tệp" in planner.asked[1][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["no_match", "too_long"])
async def test_an_edit_that_cannot_be_placed_makes_no_file_and_says_so(store, case):  # noqa: F811
    wrong = plan({**EDIT, "find": "nope"})
    planner = Planner(wrong, wrong)
    content = CODE if case == "no_match" else "x\n" * tool.MAX_FILE_CHARS
    result, made = await edit_file(store, planner, "a.py", content.encode())
    assert made == [] and tool.NOT_DONE[case] in result.text
    assert result.display["files"] == [] and result.display["writes"] is False


@pytest.mark.asyncio
async def test_an_unreadable_file_is_refused(store):  # noqa: F811
    with pytest.raises(edit_plan_tool.EditPlanError) as error:
        await edit_file(store, Planner(), "a.py", b"\xff\xfe\x00x")
    assert error.value.code == "edit_source_invalid"


@pytest.mark.asyncio
async def test_a_pasted_file_is_edited_from_the_request(store, plain_checks):  # noqa: F811
    chosen = CodeInput("inline-1", "a.py", len(CODE), None, CODE.encode())
    result = await tool.run_text_edit(
        tools_with(Planner(plan(EDIT))),
        store,
        uuid4(),
        uuid4(),
        chosen,
        "",
        office=None,
        user_texts=("Sửa lỗi",),
        known=(),
        outputs=(),
    )
    assert result.artifacts[0]["name"] == "a - bản sửa.py"


# --- the output checks ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_copy_may_keep_what_its_source_had_and_no_more(plain_checks):
    formula, plain = b"a,=1+1\n", b"a,b\n"
    with pytest.raises(GeneratedOutputError):
        await verify_text_copy(formula, "csv", plain)
    assert (await verify_text_copy(formula + b"c,d\n", "csv", formula))[0] == "text/csv"
    with pytest.raises(GeneratedOutputError):
        await verify_text_copy(b"a\x00b", "py", b"ab")
    with pytest.raises(GeneratedOutputError):
        await verify_text_copy(b"PK", "docx", b"PK")


@pytest.mark.skipif(not os.path.exists("/usr/bin/bwrap"), reason="needs /usr/bin/bwrap")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("a.py", FIXED),
        ("a.txt", "một\r\nhai\r\n"),
        ("a.md", "# Một\n\n<b>hai</b>\n"),
        ("a.csv", "a,b\n1,=A2*2\n"),
        ("a.json", '{"a": 1}\n'),
        ("a.html", "<p>một</p>\n"),
        ("a.log", "12:00 ok\n"),
    ],
)
async def test_the_real_verifier_takes_an_edited_copy(name, content):
    suffix = name.rsplit(".", 1)[1]
    assert tool.is_text_file(name)
    source = content.encode()
    await verify_text_copy(source + b"\n", suffix, source)
    with pytest.raises(GeneratedOutputError):
        await verify_text_copy(b"MZ\x00\x01\xff" * 40, suffix, source)


@pytest.mark.asyncio
async def test_a_program_still_may_not_write_a_code_file(store, plain_checks):  # noqa: F811
    outcome = await code_tool.keep_output(
        store, uuid4(), uuid4(), "x.py", b"print(1)\n", None
    )
    assert outcome["code"] == "output_type_unsupported"


# --- which turns open a code file ------------------------------------------------------------------


def test_a_code_file_is_opened_only_to_be_changed(store):  # noqa: F811
    owner = uuid4()
    kept = upload(store, owner, "tinh_luong.py", CODE.encode())
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(artifact_store=store)),
        state=SimpleNamespace(),
    )

    def opened(text):
        body = routes.ChatInput(
            messages=[{"role": "user", "content": text}],
            conversation_file_ids=[kept["id"]],
        )
        found = routes.turn_file_code_inputs(request, owner, body)
        return [item.name for item in found]

    assert opened("Sửa lỗi trong tệp tinh_luong.py giúp mình.") == ["tinh_luong.py"]
    # It speaks of a file, so CORE is asked; a question then stays an ordinary turn.
    assert opened("Tệp này làm gì vậy?") == ["tinh_luong.py"]
    assert opened("Hàm đầu làm gì vậy?") == []
    assert file_suffix("a.py") is None and file_suffix("a.py", code_files=True) == "py"


def http_turn(auth_settings, tmp_path, monkeypatch, steps, *, wants, name, said):
    """One turn on a kept text file; CORE's closed question answers ``wants``."""

    async def wants_change(inference, text, before=None):
        asked.append(text)
        return wants

    asked = []
    monkeypatch.setattr(request_intent, "wants_change", wants_change)
    monkeypatch.setattr(
        generated_output, "sniff", lambda content, suffix, reading=False: None
    )
    client, inference = agent_client(tmp_path, monkeypatch, steps)
    recorder = Recorder(inference)
    with client:
        client.app.state.code_runner = FakeRunner()
        client.app.state.product_harness.inference.plan = Planner(plan(EDIT)).plan
        kept = upload(
            client.app.state.artifact_store,
            auth_settings["principals"][0],
            name,
            CODE.encode(),
        )
        response = turn(
            client,
            auth_settings,
            [{"role": "user", "content": said}],
            attachments=[{"name": name, "content": CODE, "file_id": kept["id"]}],
        )
        made = client.app.state.artifact_store.list(
            auth_settings["principals"][0], "artifacts"
        )
    assert response.status_code == 200, response.text
    names = [[entry["name"] for entry in step] for step in recorder.catalogs]
    return "".join(content_frames(response.text)), [r["name"] for r in made], names


def test_http_a_code_file_to_fix_comes_back(auth_settings, tmp_path, monkeypatch):
    text, made, names = http_turn(
        auth_settings,
        tmp_path,
        monkeypatch,
        [
            call("file.edit_plan", {"source": "tinh_luong.py"}),
            answer("Đã thêm tham số tax."),
        ],
        wants=True,
        name="tinh_luong.py",
        said="Sửa lỗi trong tệp tinh_luong.py giúp mình.",
    )
    assert made == ["tinh_luong - bản sửa.py"]
    assert "file.edit_plan" in names[0]
    assert text.startswith("Đã thêm tham số tax.")
    assert '> Tệp mới: `"tinh_luong - bản sửa.py"`' in text


def test_http_a_question_with_edit_words_keeps_the_ordinary_turn(
    auth_settings, tmp_path, monkeypatch
):
    text, made, names = http_turn(
        auth_settings,
        tmp_path,
        monkeypatch,
        [answer("Dùng logging.")],
        wants=False,
        name="tinh_luong.py",
        said="Thêm log vào hàm này thì viết thế nào",
    )
    assert (text, made) == ("Dùng logging.", [])
    assert "file.edit_plan" not in names[0] and "web.search" in names[0]


@pytest.mark.usefixtures("files_without_orders")
def test_http_a_summary_is_answered_although_the_model_called_the_edit(
    auth_settings, tmp_path, monkeypatch
):
    """The trial's turn: one .txt, "Tóm tắt giúp mình ghi chú này.", an edit call (F2)."""
    text, made, _ = http_turn(
        auth_settings,
        tmp_path,
        monkeypatch,
        [
            call("file.edit_plan", {"source": "ghi-chu.txt", "request": "Tóm tắt"}),
            answer("Ghi chú nói về lương."),
        ],
        wants=False,
        name="ghi-chu.txt",
        said="Tóm tắt giúp mình ghi chú này.",
    )
    assert (text, made) == ("Ghi chú nói về lương.", [])


# --- whether an edit is meant -------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "said", "wants", "asks", "runs"),
    [
        ("a.xlsx", "Thêm một dòng", False, 0, True),
        ("a.xlsx", "Bảng này nói gì", False, 1, False),
        ("a.xlsx", "Dòng 3 ghi nhầm kìa", True, 1, True),
        ("a.xlsx", "Tổng ở B3 lệch rồi", True, 1, True),
        ("a.xlsx", "Bảng này nói gì", None, 1, True),
        ("a.txt", "Tóm tắt giúp mình ghi chú này.", False, 1, False),
        ("a.py", "Thêm log thì sao", False, 1, False),
    ],
)
async def test_core_is_asked_only_when_the_words_do_not_settle_it(
    store,  # noqa: F811
    monkeypatch,
    name,
    said,
    wants,
    asks,
    runs,
):
    ran, asked = [], []

    async def run(*args, **options):
        ran.append(args)
        return edit_plan_tool.not_asked_result()

    async def check():
        asked.append(True)
        return wants

    monkeypatch.setattr(edit_plan_tool, "run_edit_plan", run)
    owner = uuid4()
    kept = upload(store, owner, name)
    inputs = file_code_inputs(
        [], [UUID(kept["id"])], kept_of(store, owner), code_files=True
    ).inputs
    registry = registry_for(
        FakeRunner(),
        store,
        owner,
        inputs,
        file_edit=True,
        file_latest=said,
        edit_check=check,
    )
    for _ in range(2):
        await registry.execute("file.edit_plan", {"source": name})
    assert (len(asked), bool(ran)) == (asks, runs)
    if not runs:
        assert registry.edit_expected is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "meant"),
    [
        ('{"wants": "change_file"}', True),
        ('{"wants": "about_file"}', False),
        ('{"wants": "new_file"}', False),
        ('{"wants": "other"}', False),
        ("no json", None),
    ],
)
async def test_the_closed_question_about_a_change(reply, meant):
    assert await request_intent.wants_change(Planner(reply), "x") is meant
