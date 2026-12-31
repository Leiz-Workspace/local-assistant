"""Faults a second independent check found in the work on files in the chat (ADR-252).

Software checks only: the model's steps and CORE's closed answers are scripted.
"""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import cut_files, request_intent, routes
from apps.harness.edit_plan_tool import edit_plan_args
from src.application.services import earlier_files as files_block
from src.application.services.code_intent import chart_request
from src.application.services.created_files import (
    claims_file_edit,
    meant_file,
    same_file,
)
from tests.test_agent_create_tools import agent_client, answer, call
from tests.test_agent_file_code import (
    FakeRunner,
    Recorder,
    content_frames,
    fake_plan,
    store,
    turn,
    upload,
)
from tests.test_earlier_files import block_of, body
from tests.test_file_turn_faults import request_with

__all__ = ["store"]


def chat(
    auth_settings,
    tmp_path,
    monkeypatch,
    said,
    steps,
    *,
    kept=(),
    before=(),
    core=None,
    earlier=(),
    **fields,
):
    """One turn over the ``kept`` files of earlier messages; ``core`` answers CORE's questions.

    ``core(kind, data)`` gives the answer to one closed question, None for no answer.
    """
    seen = SimpleNamespace(asked=[])

    async def ask(inference, kind, question, schema, data):
        seen.asked.append((kind, data))
        return core(kind, data) if core else None

    monkeypatch.setattr(request_intent, "ask", ask)
    seen.plans = fake_plan(monkeypatch, "x - bản sửa.docx")
    client, inference = agent_client(tmp_path, monkeypatch, steps)
    recorder = Recorder(inference)
    messages = [
        {"role": role, "content": text}
        for role, text in zip(("user", "assistant") * 4, before)
    ]
    with client:
        client.app.state.code_runner = FakeRunner()
        held, owner = (
            client.app.state.artifact_store,
            auth_settings["principals"][0],
        )
        rows = [upload(held, owner, name, f"{name}\n".encode()) for name in kept]
        response = turn(
            client,
            auth_settings,
            [*messages, {"role": "user", "content": said}],
            conversation_file_ids=[row["id"] for row in rows],
            earlier_files=[
                *({"name": row["name"], "file_id": row["id"]} for row in rows),
                *earlier,
            ],
            **fields,
        )
    assert response.status_code == 200, response.text
    seen.raw = response.text
    seen.text = "".join(content_frames(response.text))
    seen.sources = [args["source"] for args, _ in seen.plans]
    seen.tools = [entry["name"] for entry in recorder.catalogs[0]]
    return seen


def wants(kind, files="one"):
    """CORE's answers when the message ``wants`` one kind of thing."""
    return lambda question, data: {
        "change": {"wants": kind},
        "file_count": {"new_files": files},
    }.get(question)


# --- 1: the order after a long passage -------------------------------------------------------------

PASSAGE = "Bên B bàn giao kho đúng hạn và giữ gìn tài sản chung. " * 45


def test_a_question_reads_both_ends_of_a_long_message(monkeypatch):
    seen = []

    async def ask(inference, kind, question, schema, data):
        seen.append(data)

    monkeypatch.setattr(request_intent, "ask", ask)
    order = "Thêm đoạn trên vào cuối hop-dong.docx giúp mình."
    for text in (f"{PASSAGE}\n{order}", f"{order}\n{PASSAGE}"):
        asyncio.run(request_intent.wants_change(None, text))
        asyncio.run(request_intent.wants_one_file(None, text, "docx"))
        old = {"name": "a.log", "content": "x", "cut": True}
        check = cut_files.CutFileCheck(None, [block_of(old)], text)
        asyncio.run(check.judge("Xong."))
        assert all(order in data["user_message"] for data in seen)
        assert all(
            len(data["user_message"]) < request_intent.MESSAGE_CHARS + 10
            for data in seen
        )
    assert len(seen) == 6
    assert request_intent.both_ends("ngắn") == "ngắn"


def test_http_an_order_after_a_pasted_passage_is_done(
    auth_settings, tmp_path, monkeypatch
):
    def core(kind, data):
        named = "hop-dong.docx" in data.get("user_message", "")
        said = {"wants": "change_file" if named else "other"}
        return said if kind == "change" else None

    seen = chat(
        auth_settings,
        tmp_path,
        monkeypatch,
        f"{PASSAGE}\nThêm đoạn trên vào cuối hop-dong.docx giúp mình.",
        [call("file.edit_plan", {"source": "hop-dong.docx"}), answer("Đã thêm.")],
        kept=["hop-dong.docx"],
        core=core,
    )
    assert seen.sources == ["hop-dong.docx"]


# --- 2 and 8: the file an edit is run on without a call of the model -------------------------------

THREE = [
    "hop-dong-thue-kho.docx",
    "bao-gia-kho-so-9.docx",
    "bang-luong.xlsx",
    "danh-sach-nhan-vien-moi.xlsx",
]


@pytest.mark.parametrize(
    "text",
    [
        "Cập nhật hợp đồng thuê kho theo báo giá kho số 9",
        "Sửa giá trong hợp đồng cho khớp với báo giá kho số 9",
        "Thêm vào bảng lương các người trong danh sách nhân viên mới",
        "Cập nhật số liệu theo báo giá kho số 9",
        "Cập nhật bảng tính với giá của báo giá kho số 9",
        "Sửa giá trong hợp đồng theo bao-gia-kho-so-9.docx",
        "Sửa config.yaml: đổi cổng thành 8080",
    ],
)
def test_the_file_a_change_comes_from_is_not_taken_for_the_one_to_change(text):
    assert meant_file(text, THREE) is None


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("Trong hợp đồng thuê kho, đổi điều 4 của hợp đồng thành: Nội quy", THREE[0]),
        ("Sửa báo giá kho số 9: giá thành 5", THREE[1]),
        ("Thêm một dòng vào bảng lương", THREE[2]),
        ("Thêm link https://a.vn/noi-quy.html vào hợp đồng thuê kho", THREE[0]),
    ],
)
def test_the_one_file_a_request_speaks_of_is_still_found(text, name):
    assert meant_file(text, THREE) == name


def test_a_file_that_is_not_open_is_never_another_one():
    assert meant_file("Sửa ô B3 trong a.xlsx", ["b.xlsx"], ["a.xlsx"]) is None
    assert meant_file("Sửa config.yaml", ["tinh_luong.py"]) is None
    # The upload an edited copy replaced, another way to write a name, a picture.
    copy = "tinh_luong - bản sửa.py"
    assert meant_file("Sửa tinh_luong.py", [copy], ["tinh_luong.py"]) == copy
    assert meant_file("Sửa tinh-luong.py", ["tinh_luong.py"]) == "tinh_luong.py"
    said = "Thêm chữ trong anh.png vào hợp đồng"
    assert meant_file(said, ["hop-dong.docx"], ["anh.png"]) == "hop-dong.docx"


def test_http_the_host_does_not_edit_the_source(auth_settings, tmp_path, monkeypatch):
    claim = "Đã cập nhật giá trong hợp đồng."
    seen = chat(
        auth_settings,
        tmp_path,
        monkeypatch,
        "Sửa giá trong hợp đồng cho khớp với báo giá kho số 9",
        [answer(claim), answer(claim)],
        kept=THREE[:2],
        core=wants("change_file"),
    )
    assert seen.sources == [] and claim not in seen.text
    assert "yêu cầu sửa tệp chưa hoàn thành" in seen.text


def test_http_a_file_no_longer_kept_is_told_beside_another_one(
    auth_settings, tmp_path, monkeypatch
):
    claim = "Đã sửa ô B3 trong a.xlsx thành 5."
    seen = chat(
        auth_settings,
        tmp_path,
        monkeypatch,
        "Sửa ô B3 trong a.xlsx thành 5",
        [answer(claim), answer(claim)],
        kept=["b.xlsx"],
        core=wants("change_file"),
        earlier=[{"name": "a.xlsx", "content": "B3: 4", "file_id": str(uuid4())}],
    )
    assert seen.sources == [] and claim not in seen.text
    assert "“a.xlsx” không còn được lưu trên máy" in seen.text


@pytest.mark.parametrize(
    ("mounted", "source", "found"),
    [
        ("tinh_luong.py", "config.yaml", None),
        ("tinh_luong.py", "khac.py", None),
        ("hop dong.docx", "ghi-chu.txt", None),
        ("tinh_luong.py", "tinh-luong.py", "tinh_luong.py"),
        ("tinh_luong - bản sửa.py", "tinh_luong.py", "tinh_luong - bản sửa.py"),
        ("tinh_luong.py", "def a():\n    return 1", "tinh_luong.py"),
    ],
)
def test_the_tool_refuses_another_file_of_any_kind(mounted, source, found):
    inputs = [SimpleNamespace(name=mounted)]
    if found is None:
        with pytest.raises(ValueError):
            edit_plan_args({"source": source}, inputs)
    else:
        assert edit_plan_args({"source": source}, inputs)[0] == found


def test_a_file_is_known_by_the_words_of_its_name():
    assert same_file("Hợp đồng.docx", "hop-dong - bản sửa 2.docx")
    assert not same_file("hop-dong.docx", "hop-dong.pdf")
    assert not same_file(".docx", "a.docx")


# --- 3 and 6: what CORE's answer decides -----------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "said", "draft"),
    [
        (
            "a.xlsx",
            "Viết thư báo giá mới cho khách hàng",
            "Kính gửi quý khách, Chúng tôi đã cập nhật bảng giá mới từ tháng 1.",
        ),
        ("tinh_luong.py", "Đổi 100 USD sang VND", "Đã đổi: 2,6 triệu đồng."),
        ("ghi-chu.txt", "Đổi 100 USD sang VND", "Đã đổi: 2,6 triệu đồng."),
    ],
)
def test_http_no_answer_of_core_is_no_order_to_edit(
    auth_settings, tmp_path, monkeypatch, name, said, draft
):
    seen = chat(
        auth_settings, tmp_path, monkeypatch, said, [answer(draft)] * 3, kept=[name]
    )
    assert [kind for kind, _ in seen.asked].count("change") == 1
    assert seen.sources == [] and draft in seen.text


@pytest.mark.parametrize("names", [["tinh_luong.py"], ["tinh_luong.py", "a.docx"]])
def test_http_an_agreed_fix_of_a_code_file_is_made(
    auth_settings, tmp_path, monkeypatch, names
):
    claim = "Đã sửa lỗi trong tệp tinh_luong.py."
    offer = "Dòng 2 có lỗi. Bạn có muốn tôi sửa lỗi này trong tinh_luong.py không?"
    seen = chat(
        auth_settings,
        tmp_path,
        monkeypatch,
        "Có, làm đi",
        [answer(claim), answer(claim), answer("Đã sửa.")],
        kept=names,
        before=("Mã này có lỗi gì?", offer),
        core=wants("change_file"),
    )
    assert seen.sources == ["tinh_luong.py"]


# --- 4: a diagram that is written in the answer ----------------------------------------------------

NOT_DRAWN = "không có hình biểu đồ nào được tạo"


@pytest.mark.parametrize("kept", [(), ("ghi-chu.txt",)])
@pytest.mark.parametrize(
    ("said", "text"),
    [
        (
            "Vẽ biểu đồ tư duy về rừng ngập mặn",
            "Dưới đây là biểu đồ tư duy về rừng ngập mặn:\n- Cây đước",
        ),
        (
            "Vẽ biểu đồ luồng đăng nhập bằng mermaid",
            "Đây là biểu đồ luồng:\n```mermaid\ngraph TD\n```",
        ),
    ],
)
def test_http_a_diagram_in_the_answer_gets_no_notice(
    auth_settings, tmp_path, monkeypatch, said, text, kept
):
    seen = chat(
        auth_settings, tmp_path, monkeypatch, said, [answer(text)] * 3, kept=kept
    )
    assert NOT_DRAWN not in seen.text


def test_http_a_chart_of_figures_is_still_checked(auth_settings, tmp_path, monkeypatch):
    seen = chat(
        auth_settings,
        tmp_path,
        monkeypatch,
        "Vẽ biểu đồ cột doanh thu.",
        [answer("Tôi đã vẽ biểu đồ cột doanh thu.")] * 3,
        kept=["a.csv"],
    )
    assert NOT_DRAWN in seen.text


@pytest.mark.parametrize(
    ("said", "chart"),
    [
        ("Vẽ biểu đồ cột doanh thu", True),
        ("Vẽ biểu đồ lớp 10A theo điểm", True),
        ("Create a chart of accounts for a bakery", False),
        ("ve bieu do tu duy", False),
        ("Vẽ đồ thị hàm số y = x^2 bằng ký tự", False),
    ],
)
def test_a_chart_is_drawn_from_figures(said, chart):
    assert chart_request(said) is chart


# --- 5: how many files an agreement asks for -------------------------------------------------------


def test_http_two_offered_files_stay_two(auth_settings, tmp_path, monkeypatch):
    offer = "Bạn có muốn tôi tạo hai tệp Word riêng, một hợp đồng và một báo giá không?"

    def core(kind, data):
        both = "hai tệp" in data.get("assistant_before", "")
        return (
            {"new_files": "several" if both else "one"}
            if kind == "file_count"
            else None
        )

    calls = [
        {"name": "doc.create_docx", "arguments": {"request": part}}
        for part in ("Hợp đồng thuê kho", "Báo giá kho")
    ]
    seen = chat(
        auth_settings,
        tmp_path,
        monkeypatch,
        "Có, làm đi",
        [("", calls, {}), answer("Đã tạo.")],
        before=("Kho số 9 cần giấy tờ gì?", offer),
        core=core,
    )
    counts = [data for kind, data in seen.asked if kind == "file_count"]
    assert counts == [{"user_message": "Có, làm đi", "assistant_before": offer}]
    assert seen.raw.count("event: tool_call\n") == 2


# --- 7: a short note does not take the web away ----------------------------------------------------


@pytest.mark.parametrize("name", ["ghi-chu.txt", "ghi-chu.md", "gia.csv"])
def test_http_a_short_note_leaves_the_web_tools(
    auth_settings, tmp_path, monkeypatch, name
):
    seen = chat(
        auth_settings,
        tmp_path,
        monkeypatch,
        "Giá xăng hôm nay bao nhiêu?",
        [answer("23.000 đồng.")],
        kept=[name],
    )
    assert {"web.search", "web.fetch"} <= set(seen.tools)
    assert "file.edit_plan" not in seen.tools


def test_a_short_text_file_is_opened_only_to_be_changed(store):  # noqa: F811
    owner = uuid4()
    rows = [
        upload(store, owner, "ghi-chu.txt", b"a\n"),
        upload(store, owner, "dai.txt", b"a\n" * 40000),
        upload(store, owner, "a.docx"),
    ]

    def opened(said):
        chat_body = body(said, conversation_file_ids=[row["id"] for row in rows])
        found = routes.turn_file_code_inputs(request_with(store), owner, chat_body)
        return [item.name for item in found]

    # The Word file gives the turn its edit tool, which must find every file it may be asked for.
    assert opened("Giá xăng hôm nay bao nhiêu?") == ["dai.txt", "a.docx", "ghi-chu.txt"]
    assert opened("Sửa lỗi chính tả trong ghi-chu.txt")[0] == "ghi-chu.txt"


# --- 9: the text of a picture ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "text", "noted"),
    [
        ("anh.png", "Văn bản đã sửa: Cộng hòa xã hội", False),
        ("anh.png", "Tôi đã lưu tệp đã sửa vào `anh-moi.docx`.", True),
        ("quet.pdf", "Văn bản đã sửa xong.", True),
    ],
)
def test_http_the_corrected_text_of_a_picture_is_an_answer(
    auth_settings, tmp_path, monkeypatch, name, text, noted
):
    seen = chat(
        auth_settings,
        tmp_path,
        monkeypatch,
        "Sửa lỗi chính tả trong văn bản này",
        [answer(text)] * 3,
        attachments=[{"name": name, "content": "Cộng hoà xả hội"}],
    )
    assert ("không có tệp nào được tạo hay sửa" in seen.text) is noted


def test_a_claim_beside_a_picture_needs_a_file():
    said = "Sửa chữ trong văn bản này rồi lưu thành tệp"
    assert claims_file_edit(said, "Tôi đã lưu tệp.", picture=True)
    assert not claims_file_edit(said, "Đã sửa văn bản.", picture=True)
    assert claims_file_edit(said, "Đã sửa văn bản.")


# --- 20: a file whose edited copy is newer ---------------------------------------------------------


def test_the_block_names_the_newer_edited_copy(store):  # noqa: F811
    owner = uuid4()
    first = upload(store, owner, "a.docx")
    copies = [
        store.put(owner, name.encode(), name=name, tool="code.run", run_id=uuid4())
        for name in ("a - bản sửa.docx", "a - bản sửa 2.docx", "a - kết quả.docx")
    ]
    later = upload(store, owner, "b.docx", b"b")
    other = store.put(owner, b"b", name="b.docx", tool="code.run", run_id=uuid4())
    chat_body = body(
        "Tổng là bao nhiêu?",
        earlier_files=[
            {"name": row["name"], "content": "cũ", "file_id": row["id"]}
            for row in (later, first)
        ],
        conversation_artifact_ids=[row["id"] for row in (*copies, other)],
    )
    routes.check_earlier_files(request_with(store), owner, chat_body)
    text = routes.turn_evidence(chat_body)[-1].decode()
    assert "a - bản sửa 2.docx" in text and copies[1]["id"] in text
    assert text.count("newer edited copy") == 1
    # The block can still be read back and shrunk with the note on its header line.
    small = files_block.names_only(text.encode()).decode()
    assert "a - bản sửa 2.docx" in small and small.count("[File ") == 2


def test_a_file_sent_again_after_the_edit_is_the_newest(store):  # noqa: F811
    owner = uuid4()
    upload(store, owner, "a.docx")
    copy = store.put(
        owner, b"2", name="a - bản sửa.docx", tool="code.run", run_id=uuid4()
    )
    again = upload(store, owner, "a.docx", b"3")
    chat_body = body(
        "Tổng là bao nhiêu?",
        earlier_files=[{"name": "a.docx", "content": "3", "file_id": again["id"]}],
        conversation_artifact_ids=[copy["id"]],
    )
    routes.check_earlier_files(request_with(store), owner, chat_body)
    assert b"edited copy" not in routes.turn_evidence(chat_body)[-1]


# --- 23: a file is told once in a chat -------------------------------------------------------------


def test_a_file_the_page_already_named_is_not_told_again():
    def rows(said, told):
        row = {"name": "chi.csv", "content": "gạo", "told": told}
        return routes.unread_earlier(body(said, earlier_files=[row]), ["none"])

    assert rows("Thời tiết?", False) and not rows("Thời tiết?", True)
    assert rows("chi.csv ghi gì?", True)[0]["named"]
