"""The host makes a certain new file itself after two promises (ADR-203 §54, ADR-252 §2.6)."""

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import (
    chat_tools,
    document_tools,
    earlier_picture_need,
    request_intent,
)
from src.application.services import agent_loop
from src.application.services import earlier_files as files_block
from src.application.services.created_files import named_files
from src.application.services.tool_registry import MAKER_FILES_BYTES, ToolRegistry
from test_earlier_files import FILE_ID, OLD, OWN, Asked, block_of, creation, earlier
from test_o3_cut_steps import Tools, answer, run
from test_o3_loop import core  # noqa: F401
from tests.test_agent_create_tools import answer as reply
from tests.test_agent_create_tools import fake_docx  # noqa: F401
from tests.test_file_third_check import chat

ASKED = "Tạo tệp Word tóm tắt hợp đồng thuê kho và báo giá kho số 9, mỗi tệp một đoạn."
PROMISE = "Tôi sẽ tạo hai tệp Word:\n\n1. Tóm tắt hợp đồng.\n2. Tóm tắt báo giá."
NAMES = ["hop-dong-thue-kho.docx", "bao-gia-kho-9.docx", "may-chu.log", "chi-phi.xlsx"]


def said(text):
    return [{"role": "user", "content": text}]


# --- the loop makes the call ---------------------------------------------------------------------


def check(kind, seen=None):
    """The loop's question whether an answer only promises the file, as CORE answers it."""

    async def file_promised(text, answer):
        if seen is not None:
            seen.append((text, answer))
        return None if kind is None else kind == "promise"

    return {"file_promised": file_promised}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "asked, tools",
    [
        (ASKED, ["doc.create_docx"]),
        # The rules see no order here; CORE found it before the turn, and the tool is offered.
        ("Gom ba tệp này vào một file Word.", ["doc.create_docx"]),
        ("Có, làm đi", ["doc.create_docx"]),
        ("Tạo file Excel bảng chi phí vận chuyển tháng 12.", ["sheet.create_xlsx"]),
        ("Tạo slide PowerPoint giới thiệu kho số 9.", ["deck.create_pptx"]),
        (
            "Tạo một file Word và một file Excel về chi phí kho số 9.",
            ["doc.create_docx", "sheet.create_xlsx"],
        ),
    ],
)
async def test_two_promises_make_the_file(core, asked, tools):  # noqa: F811
    seen = []
    result = await run(
        core,
        Tools(core["executed"], dict.fromkeys(tools, "A")),
        answer(PROMISE),
        answer(PROMISE),
        answer("Đã tạo tệp."),
        messages=said(asked),
        loop=check("promise", seen),
    )
    assert core["executed"] == [(name, {"request": asked}) for name in tools]
    assert result.answer == "Đã tạo tệp." and seen == [(asked, PROMISE)]
    # The promise is no part of what the last step reads.
    assert "hai tệp Word" not in json.dumps(
        core["bodies"][2]["messages"][-1], ensure_ascii=False
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["asks", "not_made", "no_order", None, "no callback"])
@pytest.mark.parametrize(
    "asked, second",
    [
        ("Khi tạo file Excel cần lưu ý gì?", "Đặt tên cột rõ ràng, mỗi dòng một mục."),
        (
            ASKED,
            "Trong các tệp bạn gửi không có báo giá kho số 9, nên tôi chưa tạo tệp.",
        ),
        (ASKED, "Bạn vui lòng cho biết tên bên A và địa chỉ kho để tôi tạo tệp."),
    ],
)
async def test_any_other_answer_stands(core, asked, second, kind):  # noqa: F811
    """Advice, a question and an honest reason were thrown away for a file nobody ordered."""
    result = await run(
        core,
        Tools(core["executed"], {"doc.create_docx": "A"}),
        answer(second),
        answer(second),
        messages=said(asked),
        loop={} if kind == "no callback" else check(kind),
    )
    assert core["executed"] == [] and result.answer.startswith(second)


@pytest.mark.asyncio
async def test_a_question_that_takes_too_long_leaves_the_answer():
    async def slow(text, answer):
        await asyncio.sleep(9)

    loop = agent_loop.AgentLoop(None, None, file_promised=slow)
    now = asyncio.get_running_loop().time()
    assert await loop.only_promised("x", "y", now + 0.02) is False


@pytest.mark.parametrize(
    "kind, made",
    [("promise", True), ("asks", False), ("not_made", False), ("no_order", False)],
)
def test_core_tells_a_promise_from_an_answer(kind, made):
    asked = []

    class Core:
        async def plan(self, messages, schema, **limits):
            asked.append(messages[0]["content"])
            return json.dumps({"kind": kind}), {}

    question = request_intent.file_promised(Core(), "Có, làm đi", PROMISE, "Tạo nhé?")
    assert asyncio.run(question) is made
    data = json.loads(asked[0].rpartition("\n")[2])
    assert data["answer"] == PROMISE and data["assistant_before"] == "Tạo nhé?"
    assert asyncio.run(request_intent.file_promised(None, "x", PROMISE)) is None


@pytest.mark.parametrize(
    "asked, kind, made",
    [
        ("Khi tạo file Word cần lưu ý gì?", "no_order", False),
        ("Bạn có thể tạo file Word không?", None, False),
        # Offered on CORE's own word (request_intent.wished_files): the rules see no order.
        ("Tóm tắt hai tệp này thành file Word.", "promise", True),
    ],
)
def test_http_only_an_order_answered_by_a_promise_makes_the_file(
    auth_settings,
    tmp_path,
    monkeypatch,
    fake_docx,  # noqa: F811
    asked,
    kind,
    made,
):
    advice = "Tôi sẽ tạo một tệp Word gồm hai đoạn." if made else "Đặt tiêu đề rõ ràng."

    def judge(question, data):
        if question == "file":
            return {"about": "new_file", "files": ["docx"]}
        return {"kind": kind} if question == "file_unmade" and kind else None

    steps = [reply(advice), reply(advice), reply("Đã tạo tệp.")]
    seen = chat(auth_settings, tmp_path, monkeypatch, asked, steps, core=judge)
    assert "file_unmade" in [question for question, _ in seen.asked]
    assert len(fake_docx) == made and (advice in seen.text) is not made


def test_a_long_request_fits_the_tool():
    cut = agent_loop.cut_units("\U0001f600" * 3000, agent_loop.JOINED_REQUEST_CHARS)
    assert len(cut) == 2000


# --- the maker gets the files the user named -----------------------------------------------------


def test_the_files_a_request_names():
    assert named_files(ASKED, NAMES) == NAMES[:2]
    assert named_files("Tạo tệp Word về an toàn kho", NAMES) == []


def long(mark, size=30000):
    return f"dòng {mark}\n" * (size // 10)


def test_a_named_file_comes_whole_and_the_others_share_the_rest():
    contract = long("hợp đồng", 9000) + "Bên A: Hợp tác xã Tân Lộc"
    block = block_of(
        earlier(NAMES[0], contract[:900], file_id=FILE_ID, cut=True),
        earlier(NAMES[2], long("nhật ký", 9000)),
        earlier(NAMES[3], "Thuê kho | 12000000"),
    )
    made = files_block.for_new_file(block, [0], {FILE_ID: contract}, 24576)
    first, log, small = files_block.parse(made)
    assert first.whole and first.text == contract
    assert small.whole and small.text == "Thuê kho | 12000000"
    assert not log.whole and 1000 < len(log.text.encode()) < 24576
    assert len(made) < 24576 + 3000


def test_named_files_stay_within_the_room():
    block = block_of(
        *(
            earlier(name, long(name, 5000), cut=True, file_id=FILE_ID)
            for name in NAMES[:2]
        )
    )
    texts = {FILE_ID: long("hợp đồng", 200000)}
    made = files_block.for_new_file(block, [0, 1], texts, MAKER_FILES_BYTES)
    assert len(made) < MAKER_FILES_BYTES + 3000
    assert [item.whole for item in files_block.parse(made)] == [False, False]


@pytest.mark.parametrize("asked, named", [(ASKED, True), ("Tạo tệp Word mới", False)])
def test_the_tool_gives_the_maker_the_whole_named_file(asked, named):
    end = "Bên A: Hợp tác xã Tân Lộc"
    contract = long("hợp đồng", 9000) + end
    block = block_of(
        earlier(NAMES[2], long("nhật ký", 9000)),
        earlier(NAMES[0], contract[:900], file_id=FILE_ID, cut=True),
    )
    calls = []

    async def made(owner, one, *, run_id):
        calls.append(one)
        return chat_tools.ToolOutcome(one, "done", evidence=b"ok")

    registry = ToolRegistry(
        SimpleNamespace(run=made),
        uuid4(),
        evidence=[OWN, block],
        memory_turn=SimpleNamespace(user_texts=(asked,)),
    )
    registry.file_tools = SimpleNamespace(whole_text=lambda identifier: contract)
    asyncio.run(registry._creation_handler("doc.create_docx")({"request": "Tóm tắt"}))
    own, given = calls[0].evidence
    assert own == OWN and (end.encode() in given) is named
    assert end in document_tools.review_source(calls[0])


@pytest.mark.parametrize(
    "request_text, kept", [("Tóm tắt tệp báo giá vào Word", True), ("Có", False)]
)
def test_a_failed_question_keeps_the_files_the_request_names(request_text, kept):
    one = creation((OWN, OLD))
    asked = Asked(TimeoutError())
    asyncio.run(earlier_picture_need.keep_needed_pictures(asked, one, request_text))
    assert tuple(one.evidence) == ((OWN, OLD) if kept else (OWN,))


def test_the_users_own_line_is_no_outline_of_the_model():
    def task(request):
        return document_tools.drafted_request(
            chat_tools.ToolCall("docx", request, owner_text=ASKED),
            "docx",
            datetime(2026, 12, 31),
        )

    assert document_tools.OUTLINE_NOTE not in task(ASKED)
    assert document_tools.OUTLINE_NOTE in task(
        "Tóm tắt hợp đồng thuê kho và báo giá kho số 9: thời hạn, giá thuê"
    )
