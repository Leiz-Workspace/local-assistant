"""ADR-230 §17: data and chart turns keep code.run while file.edit_plan is on.

Software checks only: the model is stubbed, so answer quality is not measured here.
"""

import importlib
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from apps.harness import routes
from apps.harness.assistant_flags import AGENT_EDIT_PLAN_ENV, AGENT_FILE_CODE_ENV
from src.application.services.file_turn_route import keeps_data_path
from tests.test_agent_create_tools import agent_client, answer
from tests.test_agent_file_code import FakeRunner, Recorder, store, turn, upload

__all__ = ["store"]

CSV = "month,sales\n1,10\n2,30\n"
CHART = "Vẽ biểu đồ doanh thu theo tháng từ file này"

DATA_REQUESTS = (
    CHART,
    "Tính trung vị và độ lệch chuẩn cột B",
    "Phân tích doanh thu và đưa ra nhận xét",
    "Vẽ biểu đồ sự thay đổi doanh thu theo tháng",
    "Tính phần trăm thay đổi giữa hai quý",
    "Thêm biểu đồ cột vào sheet này",
    "Chạy python tính tổng cột B",
    "Tổng doanh thu tháng 3 là bao nhiêu?",
    "Plot the change in revenue over time",
    "Compute the average of column B",
)
EDIT_REQUESTS = (
    "Thêm dòng tổng vào cuối bảng",
    "Tính tổng cột B rồi ghi vào ô B10",
    "Viết tổng cột B vào ô B10",
    "Tô đậm dòng tổng",
    "Ô tổng B3 phải là 12",
    "Tạo một dòng tổng ở cuối bảng",
    "Xóa cột trung bình",
    'Đổi tiêu đề biểu đồ thành "Doanh thu"',
    'Thêm dòng "vẽ biểu đồ tháng 5" vào bảng',
    "Them dong tong vao cuoi bang",
    "to dam dong tong",
    "Append a total row with the sum of column B",
    "The total should read 12",
    "Make the total row bold",
)


@pytest.mark.parametrize("text", DATA_REQUESTS)
def test_a_computation_or_chart_keeps_the_data_path(text):
    assert keeps_data_path(text, data_attachments=1) is True


@pytest.mark.parametrize("text", EDIT_REQUESTS)
def test_an_edit_that_mentions_data_stays_on_the_edit_path(text):
    assert keeps_data_path(text, data_attachments=1) is False


@pytest.mark.parametrize("text", [None, "", "  ", 3, "Tóm tắt tệp này"])
def test_other_messages_stay_on_the_file_path(text):
    assert keeps_data_path(text, data_attachments=1) is False


def test_a_chart_without_a_data_file_of_this_turn_stays_on_the_file_path():
    assert keeps_data_path(CHART, data_attachments=0) is False


@pytest.mark.parametrize("round_", range(4, 11))
def test_no_registered_edit_leaves_the_measured_edit_path(round_):
    corpus = importlib.import_module(f"benchmarks.file_code.corpus_r{round_}")
    moved = [
        case.case_id
        for case in corpus.cases()
        if case.kind != "question"
        and keeps_data_path(case.prompt, data_attachments=len(case.files))
    ]
    assert moved == []


# --- the routes ---------------------------------------------------------------------------


def catalogs(auth_settings, tmp_path, monkeypatch, message, on, name="data.csv"):
    """The first step's catalog and host text of one turn with a kept attachment."""
    for variable in (AGENT_FILE_CODE_ENV, AGENT_EDIT_PLAN_ENV):
        monkeypatch.setenv(variable, "1" if on else "0")
    tmp_path.mkdir(exist_ok=True)
    client, inference = agent_client(
        tmp_path, monkeypatch, [answer("Xong.")], documents=False, image=False
    )
    recorder = Recorder(inference)
    with client:
        client.app.state.code_runner = FakeRunner()
        kept = upload(
            client.app.state.artifact_store,
            auth_settings["principals"][0],
            name,
            CSV.encode(),
        )
        response = turn(
            client,
            auth_settings,
            [{"role": "user", "content": message}],
            attachments=[{"name": name, "content": CSV, "file_id": kept["id"]}],
        )
    assert response.status_code == 200, response.text
    return [entry["name"] for entry in recorder.catalogs[0]], recorder


def test_http_chart_turn_offers_code_run_with_both_flags_on(
    auth_settings, tmp_path, monkeypatch
):
    off, _ = catalogs(auth_settings, tmp_path / "off", monkeypatch, CHART, False)
    on, _ = catalogs(auth_settings, tmp_path / "on", monkeypatch, CHART, True)
    assert "code.run" in on and "file.edit_plan" not in on
    assert on == off


def test_http_edit_turn_offers_the_edit_plan_with_both_flags_on(
    auth_settings, tmp_path, monkeypatch
):
    names, _ = catalogs(
        auth_settings, tmp_path, monkeypatch, "Thêm dòng tổng vào cuối bảng", True
    )
    assert "file.edit_plan" in names and "code.run" not in names


def request_with(store, **state):
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(artifact_store=store)),
        state=SimpleNamespace(**state),
    )


def test_data_turn_needs_the_edit_flag_and_never_takes_an_edit_command(
    store, monkeypatch
):
    owner = uuid4()
    kept = upload(store, owner, "data.csv", CSV.encode())
    body = SimpleNamespace(
        attachments=[
            SimpleNamespace(name="data.csv", file_id=UUID(kept["id"]), content=CSV)
        ]
    )
    monkeypatch.setenv(AGENT_FILE_CODE_ENV, "1")
    monkeypatch.setenv(AGENT_EDIT_PLAN_ENV, "0")
    assert not routes.data_turn(request_with(store), owner, body, CHART, False)
    monkeypatch.setenv(AGENT_EDIT_PLAN_ENV, "1")
    assert routes.data_turn(request_with(store), owner, body, CHART, False)
    routed = request_with(store, file_code_inputs=("mounted",))
    assert not routes.data_turn(routed, owner, body, CHART, False)


@pytest.mark.parametrize(
    ("edit_plan", "layout", "guarded"),
    [("0", False, True), ("1", False, False), ("1", True, True)],
    ids=["file-code-only", "data-turn", "file-turn"],
)
def test_the_claim_guard_leaves_data_turns_as_with_the_flags_off(
    monkeypatch, edit_plan, layout, guarded
):
    """A computation answer is read by the guard only on a files-layout turn."""
    monkeypatch.setenv(AGENT_FILE_CODE_ENV, "1")
    monkeypatch.setenv(AGENT_EDIT_PLAN_ENV, edit_plan)
    seen = []
    monkeypatch.setattr(
        routes, "turn_files", lambda *_: SimpleNamespace(ran=True, rejected=())
    )
    monkeypatch.setattr(
        routes, "file_claim_notice", lambda *a, **k: seen.append(k) or None
    )
    assert routes.file_notice(SimpleNamespace(file_layout=layout), "Xong.") is None
    assert bool(seen) is guarded
