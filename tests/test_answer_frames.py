"""A tool result the model writes itself never reaches the user (ADR-203 §54)."""

import json
from types import SimpleNamespace

import pytest

from apps.harness import routes, stray_script
from src.application.services.agent_loop import (
    CHART_NUDGE,
    NOT_RUN_NOTE,
    compact_tool_result,
)
from src.infrastructure.code_sandbox import CodeRunResult
from src.application.services.answer_frames import (
    FrameStream,
    quotes_frames,
    without_frames,
)
from test_o3_cut_steps import Tools, answer, call, run, step
from test_o3_loop import core  # noqa: F401
from tests.test_agent_create_tools import PREFIX, agent_client, bearer
from tests.test_agent_create_tools import answer as reply
from tests.test_agent_create_tools import call as tool_call
from tests.test_agent_file_code import FakeRunner, content_frames, turn, upload

LEAD = "Tôi sẽ chạy lại mã với các thư viện cần thiết để vẽ biểu đồ:"
FRAME = (
    "[UNTRUSTED TOOL RESULT]\ncode.run: status=success exit_code=0\nFiles: none\n"
    "stdout:\nMonth 2: 14,400,000 (highest)\n[/UNTRUSTED TOOL RESULT]"
)
BLOCK = f"<tool_result>\nTool result: code.run (completed):\n{FRAME}\n</tool_result>"
FAILED = "Chương trình của lượt này chạy lỗi."
RESULT = '{"status": "success", "total": "14,400,000"}'
PLAIN = "code.run: status=success\nMonth 2: 14,400,000"
RERUN = "Tôi chạy lại:"


def said(text, role="user"):
    return {"role": role, "content": text}


def in_pieces(text, size, ending=""):
    """The text a client gets of an answer that arrives ``size`` characters at a time."""
    stream = FrameStream(ending)
    parts = [stream.feed(text[at : at + size]) for at in range(0, len(text), size)]
    return "".join([*parts, stream.feed("", last=True), stream.feed("", last=True)])


@pytest.mark.parametrize("size", [1, 3, 7, 5000])
@pytest.mark.parametrize(
    "text, shown",
    [
        (f"{LEAD}\n\n{BLOCK}", f"{LEAD}\n\n{FAILED}"),
        (BLOCK, FAILED),
        (f"```\n{BLOCK}\n```", f"```\n```\n\n{FAILED}"),
        (f"Tool result: code.run (completed):\n{FRAME}", FAILED),
        ("<tool_result>\nTổng 134.500.000", FAILED),
        ("[Host] Chưa có biểu đồ nào: bạn chưa gọi code.run.", FAILED),
        (f"Tổng là 5.\n{BLOCK}\nXong.", "Tổng là 5.\nXong."),
        (f"Tổng là 5.\n{BLOCK}", "Tổng là 5.\n"),
        (f"A:\n{BLOCK}\n[Host note: chưa tạo tệp]\nCó 2 lỗi.", "A:\nCó 2 lỗi."),
        # The forms a second review found: on one line, after a lead-in, in bold, in a list.
        (f"<tool_result>{RESULT}</tool_result>", FAILED),
        (f"Tôi chạy lại:\n<tool_result>{RESULT}</tool_result>", f"{RERUN}\n\n{FAILED}"),
        (f"Tôi chạy lại: <tool_result>\n{PLAIN}", f"{RERUN}\n\n{FAILED}"),
        (f"Tôi chạy lại: <tool_result>{RESULT}\n", f"{RERUN}\n\n{FAILED}"),
        ('<tool_result name="code.run">\nMonth 2: 14,400,000', FAILED),
        (f"**[UNTRUSTED TOOL RESULT]**\n{PLAIN}\n**[/UNTRUSTED TOOL RESULT]**", FAILED),
        (f"```\n<tool_result>\n{PLAIN}\n</tool_result>\n```", f"```\n```\n\n{FAILED}"),
        (f"<tool_output>\n{PLAIN}\n</tool_output>\nXong.", "Xong."),
        (f"- <tool_result>\n  {PLAIN}\n  </tool_result>", FAILED),
        (f"A: <tool_result>{RESULT}</tool_result> và 5.\nB", "A: và 5.\nB"),
    ],
)
def test_a_frame_of_the_model_is_taken_out(size, text, shown):
    assert in_pieces(text, size, FAILED) == shown


@pytest.mark.parametrize("size", [1, 5000])
@pytest.mark.parametrize(
    "text",
    [
        "Thẻ `<tool_result>` bọc kết quả.\n<tool_result> là thẻ của máy chủ.\n",
        "Ví dụ:\n```xml\n<tool_result>\n<total>5</total>\n</tool_result>\n```\nHết.",
        "```ini\n[Host]\nname = a\n```\n[Host] --> [Switch]",
        "| Tool | Kết quả |\n|---|---|\n> Trích dẫn\n\n[1] Nguồn\u2028dòng khác",
        "Tổng: 5\n",
        "Thẻ <tool_result> và thẻ <tool_output> là của máy chủ: <b>không</b> hiện.\n- a: b",
        "",
    ],
)
def test_words_about_a_frame_and_plain_answers_stay(size, text):
    assert in_pieces(text, size, FAILED) == text
    assert without_frames(text) == (text, False)


def test_the_start_of_a_line_waits_only_while_it_may_open_a_frame():
    stream = FrameStream()
    assert stream.feed("Tổng") == "Tổng" and stream.feed(" <tool") == " <tool"
    assert stream.feed("\n<tool") == "\n" and stream.feed("box>") == "<toolbox>"


def test_the_caller_learns_whether_anything_was_left():
    assert without_frames(f"{LEAD}\n{BLOCK}") == (LEAD, True)
    assert without_frames(f"Có 2 lỗi.\n{BLOCK}") == ("Có 2 lỗi.", False)
    assert quotes_frames([said("Giải thích <tool_result> là gì?")])
    assert not quotes_frames([said("Vẽ biểu đồ."), said(BLOCK, "assistant")])


@pytest.mark.parametrize(
    "text",
    [
        "a\n<tool_result>\nTổng 5\n</tool_result>",
        "2026 bắt đầu\n[UNTRUSTED TOOL RESULT]\n",
        "[Host] Server started\n[Host] Client joined\n[Peer] Ping 5 ms",
    ],
)
def test_a_text_the_turn_holds_may_be_quoted(text):
    """An answer that quoted a file of the user lost the quoted lines and what came after."""
    file = f"Attached file: phien.txt\n\n{text}".encode()
    assert quotes_frames([said("Tệp có gì?")], [file])
    assert quotes_frames([said(f"Lỗi ở đâu?\n{text}\nHết")])
    framed = compact_tool_result(text)[0]
    shown = SimpleNamespace(text=framed)
    lines = [f"{n}: {line}" for n, line in enumerate(text.splitlines(), 1)]
    numbered = SimpleNamespace(text=compact_tool_result("\n".join(lines))[0])
    for result in (shown, numbered):
        assert quotes_frames([], (), [result])
        assert quotes_frames(
            [], [f"Tool result: a (completed):\n{result.text}".encode()]
        )


def test_the_marks_of_the_host_itself_are_no_quote():
    reminders = [said(f"Vẽ biểu đồ.\n\n[Host] {CHART_NUDGE}"), said(CHART_NUDGE)]
    results = [SimpleNamespace(text=text) for text in (FRAME, NOT_RUN_NOTE)]
    results.append(SimpleNamespace(text=compact_tool_result("Tổng 5")[0]))
    evidence = [f"Tool result: code.run (completed):\n{FRAME}".encode(), b"a: 5"]
    assert not quotes_frames(reminders, evidence, results)


# --- the loop ------------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "written, shown, ended",
    [
        (f"{LEAD}\n\n{BLOCK}", "", "markup"),
        (BLOCK, "", "markup"),
        (f"Tổng là 5.\n{BLOCK}", "Tổng là 5.", "final_text"),
    ],
)
async def test_the_loop_takes_no_invented_result_for_an_answer(
    core,  # noqa: F811
    written,
    shown,
    ended,
):
    result = await run(
        core,
        Tools(core["executed"], {"file.search": "R"}),
        step(call()),
        answer(written),
    )
    assert (result.answer, result.exit) == (shown, ended)


@pytest.mark.asyncio
async def test_the_result_the_host_sent_does_not_open_the_way(core):  # noqa: F811
    """The host's own rows hold such frames: only the user's words let one through."""
    asked = [{"role": "user", "content": "<tool_result> là gì?"}]
    replies = (step(call()), answer(BLOCK))
    tools = Tools(core["executed"], {"file.search": "R"})
    result = await run(core, tools, *replies, messages=asked)
    assert result.answer == BLOCK


@pytest.mark.asyncio
async def test_an_answer_may_quote_the_users_file(core):  # noqa: F811
    """The line of the file and all after it were lost, and the user read that there was no result."""
    file = b"Attached file: phien.txt\n\nA\n<tool_result>\nB\n"
    text = "Dòng 2 của tệp là:\n\n<tool_result>\n\nTệp có 3 lỗi: 4, 9 và 20."
    tools = Tools(core["executed"], {"file.search": "R"})
    asked = [said("Tệp ghi gì?")]
    result = await run(core, tools, answer(text), messages=asked, evidence=[file])
    assert result.answer == text
    clean = stray_script.clean_completion_text
    kept = await clean(None, asked, {"evidence": [file]}, text)
    assert kept == text and await clean(None, asked, {}, text) != text


# --- a whole turn (K3 of the trial) --------------------------------------------------------------

CHART = "Vẽ biểu đồ cột doanh thu 10 tháng."
BROKEN = CodeRunResult(
    "error", 1, 5, b"", False, b"NameError: name 'pd' is not defined", ()
)


def chart_turn(
    auth_settings, tmp_path, monkeypatch, written, chat, content=b"a,b\n1,2\n"
):
    """The answer of a turn whose program failed and whose model then writes ``written``."""
    programs = [tool_call("code.run", {"code": f"print({n})"}) for n in range(2)]
    client, inference = agent_client(
        tmp_path, monkeypatch, [*programs, *[reply(written)] * 4]
    )

    async def stream(messages, **options):
        for at in range(0, len(written), 7):
            yield stray_script.answer_delta(written[at : at + 7])
        yield b"data: [DONE]\n\n"

    async def complete(messages, **options):
        message = {"role": "assistant", "content": written}
        return {"choices": [{"message": message, "finish_reason": "stop"}]}, {}

    inference.stream, inference.complete = stream, complete
    messages = [said(CHART)]
    with client:
        client.app.state.code_runner = FakeRunner(*[BROKEN] * 6)
        kept = upload(
            client.app.state.artifact_store,
            auth_settings["principals"][0],
            "thang-1.csv",
            content,
        )
        if chat:
            response = client.post(
                PREFIX + "/chat",
                headers=bearer(auth_settings),
                json={"messages": messages, "conversation_file_ids": [kept["id"]]},
            )
            assert response.status_code == 200, response.text
            result = response.json()["result"]
            return result["choices"][0]["message"]["content"]
        response = turn(
            client, auth_settings, messages, conversation_file_ids=[kept["id"]]
        )
        assert response.status_code == 200, response.text
        return "".join(content_frames(response.text))


@pytest.mark.parametrize("chat", [False, True], ids=["stream", "chat"])
@pytest.mark.parametrize(
    "written",
    [
        BLOCK,
        f"{LEAD}\n\n{BLOCK}",
        f"{RERUN} <tool_result>\n{PLAIN}",
        f"<tool_result>{RESULT}</tool_result>",
    ],
)
def test_http_an_invented_run_is_told_as_the_failure_it_was(
    auth_settings, tmp_path, monkeypatch, written, chat
):
    text = chart_turn(auth_settings, tmp_path, monkeypatch, written, chat)
    assert "tool_result" not in text and "UNTRUSTED" not in text
    assert "14,400,000" not in text
    assert text.count(routes.CHART_FAILED_ANSWER) == 1


@pytest.mark.asyncio
async def test_the_stream_keeps_the_finish_and_other_frames():
    finish = stray_script.sse({"choices": [{"delta": {}, "finish_reason": "stop"}]})

    async def stream():
        yield b"event: context\ndata: {}\n\n"
        for at in range(0, len(BLOCK), 9):
            yield stray_script.answer_delta(BLOCK[at : at + 9])
        yield finish
        yield b"data: [DONE]\n\n"

    got = [
        chunk
        async for chunk in stray_script.filtered_frames(stream(), FrameStream(FAILED))
    ]
    assert got == [
        b"event: context\ndata: {}\n\n",
        stray_script.answer_delta(FAILED),
        finish,
        b"data: [DONE]\n\n",
    ]
    assert json.loads(got[1][6:])["choices"][0]["delta"]["content"] == FAILED
