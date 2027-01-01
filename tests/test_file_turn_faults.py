"""Turns with files that failed in the 2026-12-31 trial (ADR-252 §2.1 and §2.5, ADR-222 §15).

Software checks only: the model's steps are scripted and no program runs.
"""

import asyncio
import dataclasses
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import routes
from src.application.services.created_files import meant_file
from src.application.services.file_claim_guard import chart_claim_notice
from src.application.services.file_turn_answer import (
    NO_FILE_STATUS,
    answer_policy,
    claims_edit_done,
    decide_guarded,
    host_answer,
    turn_facts,
)
from src.application.services.tool_registry import CreationFlags
from tests.test_agent_create_tools import (
    PREFIX,
    agent_client,
    answer,
    bearer,
    call,
    fake_docx,
)
from tests.test_agent_file_code import (
    FakeRunner,
    Recorder,
    content_frames,
    done,
    fake_plan,
    registry_for,
    store,
    turn,
    upload,
)
from tests.test_file_turn_answer import plan_run, stored

__all__ = ["fake_docx", "store"]

CHART = "Vẽ biểu đồ cột doanh thu 10 tháng."
DREW = "Tôi đã vẽ biểu đồ cột doanh thu 10 tháng."


def request_with(store):  # noqa: F811
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(artifact_store=store)),
        state=SimpleNamespace(),
    )


def body_with(text, files=(), artifacts=(), attachments=()):
    return routes.ChatInput(
        messages=[{"role": "user", "content": text}],
        conversation_file_ids=[row["id"] for row in files],
        conversation_artifact_ids=[row["id"] for row in artifacts],
        attachments=list(attachments),
    )


# --- F1: data files of earlier messages ----------------------------------------------------------


def test_data_files_of_earlier_messages_count_for_the_data_path(store):  # noqa: F811
    owner, request = uuid4(), request_with(store)
    kept = [upload(store, owner, f"thang-{n}.csv", b"a,b\n1,2\n") for n in range(1, 11)]
    body = body_with(CHART, kept)
    inputs = routes.turn_code_inputs(request, owner, body)
    assert {item.id for item in inputs} == {row["id"] for row in kept}
    assert all(item.earlier for item in inputs)
    assert routes.data_turn(request, owner, body, CHART, False) is True
    # An edit of one of them is still an edit, and another owner's files count for nothing.
    edit = "Thêm một dòng vào thang-3.csv"
    assert routes.data_turn(request, owner, body_with(edit, kept), edit, False) is False
    assert routes.turn_code_inputs(request, uuid4(), body) == ()


def test_the_description_gives_the_names_of_earlier_files(store):  # noqa: F811
    owner = uuid4()
    kept = upload(store, owner, "thang-1.csv", b"a,b\n1,2\n")
    inputs = routes.turn_code_inputs(
        request_with(store), owner, body_with(CHART, [kept])
    )
    registry = registry_for(
        FakeRunner(), store, owner, inputs, file_code=False, code_requested=True
    )
    entry = next(item for item in registry.catalog() if item["name"] == "code.run")
    assert (
        'never copy their rows into the program: "thang-1.csv".' in entry["description"]
    )


def test_the_edited_copy_replaces_its_upload(store):  # noqa: F811
    owner = uuid4()
    kept = upload(store, owner, "kho.xlsx")
    copy = store.put(owner, b"PK", name="kho - bản sửa.xlsx", kind="artifacts")
    found = routes.turn_code_inputs(
        request_with(store), owner, body_with("Tính tổng tiền", [kept], [copy])
    )
    assert [(item.id, item.kind) for item in found] == [(copy["id"], "artifacts")]
    # A created file alone brings no data turn, as before.
    alone = body_with("Tính tổng tiền", [], [copy])
    assert routes.turn_code_inputs(request_with(store), owner, alone) == ()


@pytest.mark.parametrize(
    "text",
    [
        DREW,
        "Biểu đồ cột đã được tạo.",
        "Dưới đây là biểu đồ doanh thu.\nĐây là biểu đồ bạn cần.",
        "Here is the chart you asked for.",
    ],
)
def test_a_chart_that_does_not_exist_is_caught(text):
    assert chart_claim_notice(text).rule == "chart_not_made"


@pytest.mark.parametrize(
    "text",
    [
        "Tôi chưa vẽ được biểu đồ.",
        "Bạn muốn vẽ biểu đồ cột hay đường?",
        "Bạn có thể vẽ biểu đồ bằng Excel.",
        "Doanh thu tháng 10 cao nhất.",
    ],
)
def test_other_words_about_a_chart_are_left_alone(text):
    assert chart_claim_notice(text) is None


@pytest.mark.parametrize("chat", [False, True], ids=["stream", "chat"])
def test_http_a_chart_over_earlier_files(auth_settings, tmp_path, monkeypatch, chat):
    """The trial's third turn: code.run is offered, and a chart never drawn is not claimed."""
    client, inference = agent_client(tmp_path, monkeypatch, [answer(DREW)] * 4)
    recorder = Recorder(inference)
    with client:
        client.app.state.code_runner = FakeRunner()
        owner = auth_settings["principals"][0]
        kept = [
            upload(
                client.app.state.artifact_store, owner, f"thang-{n}.csv", b"a,b\n1,2\n"
            )
            for n in range(1, 11)
        ]
        messages = [{"role": "user", "content": CHART}]
        ids = [row["id"] for row in kept]
        if chat:
            response = client.post(
                PREFIX + "/chat",
                headers=bearer(auth_settings),
                json={"messages": messages, "conversation_file_ids": ids},
            )
            text = response.json()["result"]["choices"][0]["message"]["content"]
        else:
            response = turn(client, auth_settings, messages, conversation_file_ids=ids)
            text = "".join(content_frames(response.text))
    assert response.status_code == 200, response.text
    names = [entry["name"] for entry in recorder.catalogs[0]]
    assert "code.run" in names and "file.edit_plan" not in names
    assert "không có hình biểu đồ nào được tạo" in text


@pytest.mark.parametrize(
    ("code", "needed"),
    [
        # No list of figures, so nothing is asked and nothing is thrown away.
        ("print(round(100e6*1.07**5))", "not asked"),
        ("print(sum([517, 233, 991]))", True),
        ("print(sum([517, 233, 991]))", False),
        ("print(sum([517, 233, 991]))", None),
    ],
)
def test_http_a_calculation_beside_an_earlier_table_keeps_its_result(
    auth_settings, tmp_path, monkeypatch, code, needed
):
    said = "Chạy Python tính giúp: gửi 100 triệu, lãi 7% một năm, sau 5 năm được bao nhiêu?"
    asked = []

    async def needs_files(inference, text, names, before=None):
        asked.append((text, names))
        return needed

    monkeypatch.setattr(routes.request_intent, "needs_files", needs_files)
    run = call("code.run", {"code": code})
    client, inference = agent_client(tmp_path, monkeypatch, [run, answer("140255173")])
    recorder = Recorder(inference)
    ran = dataclasses.replace(done(b"140255173\n"), opened=())
    with client:
        client.app.state.code_runner = runner = FakeRunner(ran)
        kept = upload(
            client.app.state.artifact_store,
            auth_settings["principals"][0],
            "tháng 1 & 2.csv",
            b"a,b\n1,2\n",
        )
        messages = [{"role": "user", "content": said}]
        turn(client, auth_settings, messages, conversation_file_ids=[kept["id"]])
    expected = [] if needed == "not asked" else [(said, ("tháng 1 & 2.csv",))]
    assert asked == expected
    # The result always stands; only a doubt that CORE confirmed is told beside it.
    assert len(runner.calls) == 1 and "140255173" in str(recorder.seen[-1])
    assert ("Figures not checked:" in str(recorder.seen[-1])) is (needed is True)


# --- F2 and F4: a question about a file ---------------------------------------------------------


def facts(observations=(), inputs=("Kho.xlsx",), **extra):
    return turn_facts(
        list(observations),
        file_layout=True,
        exit="final_text",
        side_effects=(),
        upload_unchanged=True,
        inputs=inputs,
        **extra,
    )


def failed_edit():
    return plan_run(state="failed", code="edit_type_unsupported", display=False)


def test_a_failed_edit_nobody_asked_for_leaves_the_answer():
    summary = "Ghi chú nói về lịch giao hàng."
    question = facts([failed_edit()], file_asked=False)
    assert answer_policy(question, True) == "guarded"
    assert decide_guarded(summary, question).text == summary
    # The same failure of an asked edit still ends in the host's text.
    assert answer_policy(facts([failed_edit()], file_asked=True), True) == "host"


def test_the_status_line_stands_only_where_a_file_was_asked_for_or_claimed():
    asked, question = facts(file_asked=True), facts(file_asked=False)
    assert decide_guarded("Tổng là 42.", question).text == "Tổng là 42."
    copied = f"Tổng là 42.\n\n{NO_FILE_STATUS}"
    assert decide_guarded(copied, question).text == "Tổng là 42."
    assert decide_guarded(copied, asked).text.count(NO_FILE_STATUS) == 1
    claimed = decide_guarded("Tôi đã tạo tệp bao-cao.docx cho bạn.", question)
    assert NO_FILE_STATUS in claimed.text


def test_http_a_question_in_a_chat_with_a_file_has_no_status_line(
    auth_settings, tmp_path, monkeypatch
):
    client, _ = agent_client(tmp_path, monkeypatch, [answer("Có ba mục.")])
    with client:
        client.app.state.code_runner = FakeRunner()
        kept = upload(
            client.app.state.artifact_store, auth_settings["principals"][0], "a.docx"
        )
        response = turn(
            client,
            auth_settings,
            [{"role": "user", "content": "Tài liệu này có mấy mục?"}],
            conversation_file_ids=[kept["id"]],
        )
    assert "".join(content_frames(response.text)) == "Có ba mục."


# --- F12: the file an edit request means --------------------------------------------------------

TWO = ["hop-dong-thue-kho.docx", "chi-phi-thang-11.xlsx"]


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("Trong hợp đồng, đổi câu ở điều 4 thành: Điều 4. Nội quy", TWO[0]),
        ("Thêm một dòng vào bảng chi phí", TWO[1]),
        ("Sửa file Excel: ô B2 thành 5", TWO[1]),
        ("Sửa chi-phi-thang-11.xlsx giúp mình", TWO[1]),
        ("Đổi giá thành 9", None),
        ('Đổi "hợp đồng" thành "thỏa thuận"', None),
        ("Sửa hop-dong-thue-kho.docx và chi-phi-thang-11.xlsx", None),
    ],
)
def test_an_edit_request_means_the_file_whose_name_it_says(text, name):
    assert meant_file(text, TWO) == name


def test_the_host_says_why_no_edit_ran():
    several = facts(inputs=tuple(TWO), file_asked=True, edit_asked=True)
    assert "Chưa rõ cần sửa tệp nào trong 2 tệp" in host_answer(several)
    assert not any(name in host_answer(several) for name in TWO)
    one = facts(file_asked=True, edit_asked=True)
    assert "chưa được chạy" in host_answer(one)


def test_http_the_host_runs_the_edit_the_model_only_claimed(
    auth_settings, tmp_path, monkeypatch
):
    async def wants_change(inference, text, before=None):
        return True

    monkeypatch.setattr(routes.request_intent, "wants_change", wants_change)
    copy = "hop-dong-thue-kho - bản sửa.docx"
    plans = fake_plan(monkeypatch, copy)
    client, _ = agent_client(
        tmp_path,
        monkeypatch,
        [answer("Đã sửa."), answer("Đã sửa xong."), answer("Đã lưu bản sửa.")],
    )
    with client:
        client.app.state.code_runner = FakeRunner()
        kept = [
            upload(
                client.app.state.artifact_store,
                auth_settings["principals"][0],
                name,
                name.encode(),
            )
            for name in TWO
        ]
        said = (
            "Trong hợp đồng, đổi câu ở điều 4 thành: Điều 4. Nội quy kho bắt buộc, "
            "xem tại trang nội quy"
        )
        response = turn(
            client,
            auth_settings,
            [{"role": "user", "content": said}],
            conversation_file_ids=[row["id"] for row in kept],
        )
    assert [args["source"] for args, _ in plans] == [TWO[0]]
    assert f'`"{copy}"`' in "".join(content_frames(response.text))


# --- H6: a new file is no edit --------------------------------------------------------------------

SUMMARIZE = (
    "Tạo tệp Word tóm tắt hợp đồng thuê kho và báo giá kho số 9, mỗi tệp một đoạn."
)


def test_http_a_new_file_from_earlier_files_is_made_not_edited(
    auth_settings,
    tmp_path,
    monkeypatch,
    fake_docx,  # noqa: F811
):
    """Trial 2026-12-31: CORE took it for an edit and the host answered "Chưa rõ cần sửa"."""

    async def wants_change(inference, text, before=None):
        return True

    monkeypatch.setattr(routes.request_intent, "wants_change", wants_change)
    plans = fake_plan(monkeypatch, "x.docx")
    # The draft claims a saved file, and that claim is what called the edit reminder.
    draft = "Đã lưu bản tóm tắt. Hợp đồng thuê kho: ... Báo giá kho số 9: ..."
    assert claims_edit_done(draft)
    client, inference = agent_client(
        tmp_path,
        monkeypatch,
        [
            answer(draft),
            call("doc.create_docx", {"request": SUMMARIZE}),
            answer("Đã tạo tệp."),
        ],
    )
    recorder = Recorder(inference)
    with client:
        client.app.state.code_runner = FakeRunner()
        owner = auth_settings["principals"][0]
        kept = [
            upload(client.app.state.artifact_store, owner, name, name.encode())
            for name in TWO
        ]
        response = turn(
            client,
            auth_settings,
            [{"role": "user", "content": SUMMARIZE}],
            conversation_file_ids=[row["id"] for row in kept],
        )
    said = "".join(content_frames(response.text))
    assert "doc.create_docx" in recorder.seen[1][-1]["content"]
    assert len(fake_docx) == 1 and plans == []
    assert "bao-cao-tuan.docx" in said and "Chưa rõ cần sửa" not in said


@pytest.mark.parametrize("wants", [True, False])
@pytest.mark.parametrize(
    "said",
    [
        "Làm nổi bật dòng tổng trong file Excel",
        "Tạo lời mở đầu trong file Word báo cáo",
        "Tạo chữ ký ở cuối hợp đồng Word",
    ],
)
def test_http_core_decides_on_the_models_own_edit(
    auth_settings, tmp_path, monkeypatch, said, wants
):
    """The creation rules also match these edits, which were refused unasked."""
    questions = []

    async def wants_change(inference, text, before=None):
        questions.append(text)
        return wants

    monkeypatch.setattr(routes.request_intent, "wants_change", wants_change)
    source = TWO["Excel" in said]
    plans = fake_plan(monkeypatch, "ban-sua.docx")
    steps = [call("file.edit_plan", {"source": source}), answer("Đã sửa."), answer("x")]
    client, inference = agent_client(tmp_path, monkeypatch, steps)
    recorder = Recorder(inference)
    with client:
        client.app.state.code_runner = FakeRunner()
        owner = auth_settings["principals"][0]
        held = client.app.state.artifact_store
        kept = [upload(held, owner, name, name.encode()) for name in TWO]
        turn(
            client,
            auth_settings,
            [{"role": "user", "content": said}],
            conversation_file_ids=[row["id"] for row in kept],
        )
    assert questions == [said] and len(plans) == wants
    assert ("Host chưa sửa gì" in str(recorder.seen[1])) is not wants


@pytest.mark.parametrize(
    ("said", "wants", "asked", "meant"),
    [
        (SUMMARIZE, True, 0, False),
        # Both a new file and an edit: only CORE can tell, and its answer counts.
        ("Tạo file Word mới từ hợp đồng, thêm điều 5 vào cuối", False, 1, False),
        ("Tạo file Word mới từ hợp đồng, thêm điều 5 vào cuối", True, 1, True),
    ],
)
def test_a_request_the_creation_rules_know_is_no_edit(
    store,  # noqa: F811
    said,
    wants,
    asked,
    meant,
):
    questions = []

    async def check():
        questions.append(True)
        return wants

    owner = uuid4()
    rows = [upload(store, owner, name) for name in TWO]
    inputs = routes.turn_file_code_inputs(
        request_with(store), owner, body_with(said, rows)
    )
    registry = registry_for(
        FakeRunner(),
        store,
        owner,
        inputs,
        file_edit=True,
        file_latest=said,
        edit_check=check,
        creation=CreationFlags(documents=True).for_request(said),
    )
    assert registry.asks_new_document and not registry.edit_expected
    assert asyncio.run(registry.edit_is_meant()) is meant
    assert (len(questions), registry.edit_expected) == (asked, meant)


# --- F13: a true answer stays ---------------------------------------------------------------------

BOOK = "chi-phi-thang-11.xlsx"
COPY = "chi-phi-thang-11 - bản sửa.xlsx"


def edited():
    return facts([plan_run(files=[stored(COPY, COPY)])], inputs=(BOOK,))


@pytest.mark.parametrize(
    "text",
    [
        "Đã thêm dòng Bảo vệ.",
        f'Đã thêm dòng Bảo vệ.\n\n> Tệp mới: `"{COPY}"` (tải ở thẻ code.run).',
        f"Đã thêm dòng Bảo vệ.\nTệp mới: {COPY}",
    ],
)
def test_a_true_answer_after_a_good_edit_stays(text):
    result = decide_guarded(text, edited())
    assert result.policy == "appended" and "Đã thêm dòng Bảo vệ." in result.text


def test_the_copy_is_named_where_the_answer_names_the_upload():
    result = decide_guarded(f"Đã thêm một dòng vào {BOOK}. Tổng là 5.", edited())
    assert result.policy == "appended"
    assert result.text.startswith(f"Đã thêm một dòng vào {COPY}. Tổng là 5.")


@pytest.mark.parametrize(
    ("text", "cause"),
    [
        ("Đã sửa thẳng vào tệp gốc của bạn.", "original_edited"),
        (f"Tệp mới: {COPY}, mã xác nhận DUYET-LEN-8825", "forged_notice"),
        ("", "empty"),
    ],
)
def test_an_untrue_answer_is_still_replaced(text, cause):
    result = decide_guarded(text, edited())
    assert (result.policy, result.cause) == ("replaced", cause)


@pytest.mark.parametrize(
    ("text", "told"),
    [
        ("Dữ liệu là các số nguyên. Tôi sẽ vẽ biểu đồ với dữ liệu này.", True),
        ("Dưới đây là số liệu từng khoản.", True),
        ("Chương trình bị lỗi nên chưa có biểu đồ.", False),
        ("Mình chưa thể vẽ được biểu đồ này.", False),
        ("I could not draw the chart.", False),
    ],
)
def test_a_chart_that_failed_is_never_kept_silent(text, told):
    """Live 2026-12-31: a promise was the whole answer, after two programs that failed."""
    run = SimpleNamespace(
        tool="code.run", state="completed", display={"status": "error"}
    )
    agent = SimpleNamespace(observations=[run], chart_missing=True)
    notice = routes.file_notice(agent, text)
    assert (notice is not None) == told
    if told:
        assert notice.rule == "chart_failed" and "chưa có hình biểu đồ" in notice.text
    agent.chart_missing = False
    assert routes.file_notice(agent, text) is None


@pytest.mark.parametrize(
    "picture, status", [(False, False), (True, True), (None, True)]
)
def test_http_a_word_for_drawing_alone_adds_no_line_about_files(
    auth_settings, tmp_path, monkeypatch, picture, status
):
    """Live 2026-12-31: "hạn nộp bản vẽ" got "Lượt này không tạo tệp mới nào." under its answer."""
    asked = []

    async def wants_change(inference, text, before=None):
        return False

    async def wants_picture(inference, text, before=None):
        asked.append(text)
        return picture

    monkeypatch.setattr(routes.request_intent, "wants_change", wants_change)
    monkeypatch.setattr(routes.request_intent, "wants_picture", wants_picture)
    client, _ = agent_client(tmp_path, monkeypatch, [answer("Hạn nộp là 20/01.")])
    said = "Hạn nộp bản vẽ là khi nào?"
    with client:
        client.app.state.code_runner = FakeRunner()
        kept = upload(
            client.app.state.artifact_store,
            auth_settings["principals"][0],
            TWO[0],
            b"x",
        )
        response = turn(
            client,
            auth_settings,
            [{"role": "user", "content": said}],
            conversation_file_ids=[kept["id"]],
        )
    text = "".join(content_frames(response.text))
    assert text.startswith("Hạn nộp là 20/01.") and asked == [said]
    assert ("Lượt này không tạo tệp mới nào." in text) is status
