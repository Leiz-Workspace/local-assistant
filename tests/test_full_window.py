"""Turns that fill the model's window: what gives way, in which order, and who is told."""

import json
from datetime import datetime, timezone

import httpx
import pytest

from apps.api.runtime.presets import CONTEXT_SIZE
from apps.harness import inference as inference_module
from apps.harness import routes
from apps.harness.inference import ProductInference
from src.application.services.agent_loop import _tool_spec
from src.application.services.tool_registry import ToolRegistry
from test_harness_chat_stream import frames
from test_o3_cut_steps import (
    COMPACT,
    Tools,
    answer,
    call,
    history,
    notices,
    run,
    searches,
    step,
    tool_rows,
)
from test_o3_loop import core  # noqa: F401
from tests.test_agent_create_tools import agent_client
from tests.test_product_harness import PREFIX, bearer

FILE_ID = "6f1c2b8e-3d4a-4b5c-9d6e-7f8091a2b3c4"
SEARCH = {"web.search": "R"}


class Wide(Tools):
    """Ten tools with long descriptions, about 3,800 tokens as CORE counts them."""

    def __init__(self, executed, text="row"):
        names = ["web.search", *(f"file.t{number}" for number in range(9))]
        super().__init__(executed, dict.fromkeys(names, "R"), text)

    def catalog(self):
        return [{**item, "description": "d" * 1400} for item in super().catalog()]


def prompt_tokens(body):
    """What CORE counts: the messages and the tool list, four bytes per token."""
    texts = sum(len(row["content"].encode()) for row in body["messages"])
    return (texts + len(json.dumps(body.get("tools") or []))) // 4


@pytest.fixture
def window(core):  # noqa: F811
    """``core`` whose model refuses a prompt longer than its window, as llama.cpp does."""
    core["refused"] = []

    async def handler(request):
        if not request.url.path.endswith("/chat/completions"):
            return httpx.Response(404)
        body = json.loads(request.content)
        if "response_format" in body:
            return httpx.Response(500)
        if prompt_tokens(body) >= CONTEXT_SIZE:
            core["refused"].append(body)
            error = {"code": 400, "type": "exceed_context_size_error", "message": "x"}
            return httpx.Response(400, json={"error": error})
        core["bodies"].append(body)
        if not body.get("stream"):
            return httpx.Response(200, json={"choices": [core["replies"].pop(0)]})
        events = [
            {"choices": [{"delta": {"content": "Trả lời."}}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        ]
        lines = [f"data: {json.dumps(item)}\n\n" for item in events]
        return httpx.Response(200, text="".join(lines) + "data: [DONE]\n\n")

    core["inference"] = ProductInference(transport=httpx.MockTransport(handler))
    return core


def attached(name, size, letter="x"):
    return f"Attached file: {name}\n\n".encode() + letter.encode() * size


def question(tokens):
    return [{"role": "user", "content": "Tóm tắt: " + "a" * 4 * tokens}]


def text_of(body):
    return json.dumps(body["messages"], ensure_ascii=False)


# --- evidence of the turn ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_guess_for_the_tool_list_costs_no_attached_file(window):
    """Both files fit beside the real tool list, although not beside the high guess of it."""
    files = [attached("a.txt", 60000), attached("b.txt", 50000, "y")]
    result = await run(window, Wide(window["executed"]), answer(), evidence=files)
    (body,) = window["bodies"]
    assert "x" * 60000 in text_of(body) and "y" * 50000 in text_of(body)
    assert result.answer == "Hạn là ngày 15."


@pytest.mark.asyncio
async def test_old_pairs_go_before_an_attached_file(window):
    files = [attached("a.txt", 60000), attached("b.txt", 45000, "y")]
    await run(
        window,
        Wide(window["executed"]),
        answer(),
        evidence=files,
        messages=history(2, 1500),
        compact=COMPACT,
    )
    (body,) = window["bodies"]
    assert "y" * 45000 in text_of(body) and "cũ 0" not in text_of(body)
    assert notices(window) == [{"kind": "host_notice", "code": "history_left_out"}]


@pytest.mark.asyncio
async def test_files_without_room_show_their_start_and_are_named(window):
    """Two long files share the room; the model and the user read which ones were cut."""
    files = [attached("a.txt", 65000), attached("b: hai.txt", 65000, "y")]
    result = await run(
        window,
        Wide(window["executed"]),
        answer(),
        evidence=files,
        attachments=[
            files[0],
            attached(f"b: hai.txt (file_id={FILE_ID})", 65000, "y"),
        ],
    )
    (body,) = window["bodies"]
    text = text_of(body)
    assert 40000 < text.count("x" * 100) * 100 < 65000
    # The marker of a kept file is longer than that of one without an id.
    assert abs(text.count("x" * 100) - text.count("y" * 100)) <= 5
    # The id lets the model open the part it needs with a file tool; without one it is told.
    assert FILE_ID in text and text.count("shortened here to fit") == 1
    assert text.count("only the start of this file is shown") == 1
    assert "“a.txt”" in result.answer and "“b: hai.txt”" in result.answer


@pytest.mark.asyncio
async def test_files_cut_for_a_result_are_named_too(window):
    """Both files are whole in the first step; after three results only their starts are."""
    files = [attached("a.txt", 60000), attached("b.txt", 52000, "y")]
    result = await run(
        window,
        Wide(window["executed"], text="kết quả " + "b" * 7000),
        step(*(call("web.search", json.dumps({"query": str(n)})) for n in range(3))),
        answer(),
        evidence=files,
    )
    first, second = window["bodies"]
    assert "x" * 60000 in text_of(first) and "y" * 52000 in text_of(first)
    assert "x" * 60000 not in text_of(second) and "y" * 52000 not in text_of(second)
    assert "x" * 20000 in text_of(second) and "y" * 20000 in text_of(second)
    assert text_of(second).count("kết quả") == 3
    assert "“a.txt”" in result.answer and "“b.txt”" in result.answer


# --- the message and the results ----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("tokens", [26500, 27500, 28400])
async def test_a_long_message_is_sent_without_the_old_pairs(window, tokens):
    messages = [*history(4, 2000)[:-1], *question(tokens)]
    result = await run(
        window,
        Wide(window["executed"]),
        answer(),
        messages=messages,
        compact=COMPACT,
    )
    assert result.answer == "Hạn là ngày 15."
    (body,) = window["bodies"]
    assert [row["role"] for row in body["messages"]] == ["system", "user"]
    assert len(notices(window)) == 1


@pytest.mark.asyncio
async def test_a_refused_step_is_sent_again_without_the_old_pairs(window, monkeypatch):
    """The guess of the tool list can be too low: CORE's own refusal drops the pairs."""
    monkeypatch.setattr(inference_module, "tool_tokens", lambda tools: 0)
    messages = [*history(1, 4000)[:-1], *question(26500)]
    result = await run(
        window, Wide(window["executed"]), answer(), messages=messages, compact=COMPACT
    )
    assert result.answer and len(window["refused"]) == 1
    assert "cũ 0" in text_of(window["refused"][0])
    assert "cũ 0" not in text_of(window["bodies"][0])


@pytest.mark.asyncio
@pytest.mark.parametrize("compact", [None, COMPACT])
async def test_pairs_pushed_out_are_told_with_and_without_a_summary(window, compact):
    registry = Tools(window["executed"], SEARCH, text="b" * 8000)
    options = {} if compact is None else {"compact": compact}
    await run(
        window, registry, *searches(1), answer(), messages=history(5, 6100), **options
    )
    assert notices(window) == [{"kind": "host_notice", "code": "history_left_out"}]


@pytest.mark.asyncio
async def test_a_tool_runs_in_a_chat_of_127_pairs(window):
    """The bound of 256 messages is the client's; the turn's own rows come on top."""
    registry = Tools(window["executed"], SEARCH)
    result = await run(
        window,
        registry,
        *searches(1),
        answer(),
        messages=history(127, 1),
        compact=COMPACT,
    )
    assert result.answer == "Hạn là ngày 15." and len(window["executed"]) == 1
    with pytest.raises(ValueError, match="invalid_messages"):
        await run(window, registry, answer(), messages=history(128, 1))


async def answered(window, messages, preset, agent, evidence=()):
    """The answer route's own request after ``agent``: (context frame, text)."""
    turn = {"preset": preset, "evidence": list(evidence)}
    options = routes.agent_answer_options(turn, agent)
    text = b""
    async for chunk in window["inference"].stream(messages, product=True, **options):
        text += chunk
    parsed = frames(text.decode())
    context = next(json.loads(data) for event, data in parsed if event == "context")
    return context, routes.stream_delta_text(text)


@pytest.mark.asyncio
@pytest.mark.parametrize("preset", ["fast", "balanced", "deep"])
@pytest.mark.parametrize("tokens", [30000, 30700, 31300])
async def test_a_result_that_fills_the_window_still_gets_an_answer(
    window, monkeypatch, tokens, preset
):
    """The answer takes a smaller level, then a shorter result, instead of failing."""
    registry = Tools(window["executed"], SEARCH, text="giá 42 " + "b" * 7900)
    messages = question(tokens)
    result = await run(window, registry, *searches(1), messages=messages)
    assert (result.answer, result.exit, result.window_full) == ("", "budget", True)
    context, text = await answered(window, messages, preset, result)
    assert context["preset_selected"] == "fast" and text.startswith("Trả lời.")
    sent = text_of(window["bodies"][-1])
    told = "không dựa vào kết quả đó" in text
    # Either the result is there, or the model and the user both read that it is not.
    assert ("giá 42" in sent) != told
    assert told == ("does not fit beside the user's long message" in sent)
    if "giá 42" in sent:
        assert "no further tool could run" in sent


@pytest.mark.asyncio
async def test_an_answer_tells_which_file_it_read_the_start_of(window):
    """The model reads it in the prompt; the page gets the place of the file."""
    registry = Tools(window["executed"], SEARCH, text="b" * 7900)
    hand_over = answer("<tool_call>{}</tool_call>")
    messages = question(16000)
    files = [attached("a.txt", 60000)]
    result = await run(window, registry, *searches(1), hand_over, messages=messages)
    context, _ = await answered(window, messages, "fast", result, files)
    assert context["included_evidence"] == [0, 1]
    assert context["omitted_evidence"] == []
    assert context["shortened"] == [{"index": 1}]
    sent = text_of(window["bodies"][-1])
    assert "Attached file: a.txt" in sent and "xxxx" in sent
    assert "only the start of this file is shown" in sent


# --- through the routes --------------------------------------------------------------------------


def post(window, tmp_path, monkeypatch, auth_settings, path, tokens, **extra):
    client, _ = agent_client(tmp_path, monkeypatch, [])

    async def execute(self, name, args):
        window["executed"].append(name)
        return type("R", (), {"text": "giá 42 " + "b" * 7900, "truncated": False})()

    offered = ToolRegistry.catalog

    def catalog(self):
        """The product's own tools with room taken as by the full list."""
        return tuple({**item, "description": "d" * 1800} for item in offered(self))

    monkeypatch.setattr(ToolRegistry, "execute", execute)
    monkeypatch.setattr(ToolRegistry, "catalog", catalog)
    with client:
        client.app.state.product_harness.inference = window["inference"]
        return client.post(
            PREFIX + path,
            headers=bearer(auth_settings),
            json={"messages": question(tokens), "preset": "fast", **extra},
        )


def test_a_message_too_long_for_the_tools_is_answered_without_them(
    window, auth_settings, tmp_path, monkeypatch
):
    reply = post(window, tmp_path, monkeypatch, auth_settings, "/chat/stream", 30500)
    parsed = frames(reply.text)
    assert parsed[-1] == ("message", "[DONE]")
    assert not [data for event, data in parsed if event == "error"]
    assert "Trả lời." in reply.text and window["executed"] == []
    assert routes.WITHOUT_TOOLS_ANSWER in routes.stream_delta_text(reply.content)
    (body,) = window["bodies"]
    assert not body.get("tools")


def test_a_turn_stopped_by_its_results_says_so(
    window, auth_settings, tmp_path, monkeypatch
):
    calls = [call("calc", json.dumps({"expression": f"1+{n}"})) for n in range(3)]
    window["replies"].append(step(*calls))
    reply = post(window, tmp_path, monkeypatch, auth_settings, "/chat/stream", 27800)
    text = routes.stream_delta_text(reply.content)
    assert window["executed"] == 3 * ["calc"] and text.startswith("Trả lời.")
    assert routes.STOPPED_EARLY_ANSWER in text
    assert "giá 42" in text_of(window["bodies"][-1])


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_a_message_too_long_for_any_answer_is_only_an_error(
    window, auth_settings, tmp_path, monkeypatch, path
):
    """No host note beside the error: nothing was answered."""
    reply = post(window, tmp_path, monkeypatch, auth_settings, path, 33000)
    assert "context_overflow" in reply.text and window["bodies"] == []
    assert "Lưu ý" not in reply.text and "L\\u01b0u" not in reply.text
    assert routes.stream_delta_text(reply.content) == ""


# --- calls that did not run, and the turn's own date -----------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments, finish", [("{", "tool_calls"), ("{}", "length"), ("", "length")]
)
async def test_a_call_to_be_made_again_is_still_offered(window, arguments, finish):
    """A read beside it narrows the catalog, which used to take the refused tool away."""
    registry = Tools(
        window["executed"],
        {"web.search": "R", "file.search": "R", "mcp.notes.add": "A"},
    )
    await run(
        window,
        registry,
        step(call("web.search"), call("mcp.notes.add", arguments), finish=finish),
        step(call("mcp.notes.add")),
        answer(),
    )
    assert [name for name, _ in window["executed"]] == ["web.search", "mcp.notes.add"]
    offered = [item["function"]["name"] for item in window["bodies"][1]["tools"]]
    assert "mcp.notes.add" in offered and "file.search" not in offered


@pytest.mark.asyncio
async def test_a_web_query_stays_closed_after_a_private_read_and_is_told(window):
    registry = Tools(window["executed"], {"web.search": "R", "file.search": "R"})
    await run(
        window,
        registry,
        step(call("file.search"), call("web.search", "{")),
        answer(),
    )
    second = window["bodies"][1]
    offered = [item["function"]["name"] for item in second["tools"]]
    told = "No longer offered in this turn after what was read: web.search"
    assert "web.search" not in offered and told in text_of(second)


@pytest.mark.asyncio
async def test_a_call_cut_right_after_its_name_does_not_run(window):
    """Its empty arguments are no request without arguments."""
    registry = Tools(window["executed"], {"file.search": "R"})
    await run(window, registry, step(call(arguments=""), finish="length"), answer())
    assert window["executed"] == []
    assert "output limit" in tool_rows(window["bodies"][1])[0]["content"]


@pytest.mark.asyncio
async def test_an_uncut_call_without_arguments_still_runs(window):
    registry = Tools(window["executed"], {"file.search": "R"})
    await run(window, registry, step(call(arguments="")), answer())
    assert window["executed"] == [("file.search", {})]


@pytest.mark.asyncio
async def test_a_reminder_keeps_the_hosts_calendar_on_the_users_message(window):
    registry = Tools(window["executed"], {"doc.create_docx": "A"})
    asked = "Viết tệp Word thông báo họp thứ Hai tuần sau"
    await run(
        window,
        registry,
        answer("Đây là nội dung thông báo."),
        step(call("doc.create_docx")),
        answer("Đã tạo tệp."),
        messages=[{"role": "user", "content": asked}],
        now=datetime(2026, 12, 30, 3, tzinfo=timezone.utc),
    )
    rows = [
        next(r["content"] for r in body["messages"] if r["content"].startswith(asked))
        for body in window["bodies"]
    ]
    assert len(rows) == 3 and "4/1/2027" in rows[0]
    assert rows[1] == rows[0] and rows[2] == rows[0]
    reminder = window["bodies"][1]["messages"][-1]["content"]
    assert reminder.startswith("[Host]") and "4/1/2027" not in reminder


# --- room for the reply ---------------------------------------------------------------------------


@pytest.fixture
def cutting(window):
    """``window`` whose creation calls are cut where llama.cpp cuts them.

    ``need`` is what the call takes; the limits are max_tokens and the end of the window.
    """
    window["need"] = 2000
    window["rooms"] = []

    async def handler(request):
        body = json.loads(request.content)
        if not body.get("tools") or window["executed"]:
            window["bodies"].append(body)
            return httpx.Response(200, json={"choices": [answer("Đã tạo tệp.")]})
        room = CONTEXT_SIZE - prompt_tokens(body)
        if room <= 0:
            window["refused"].append(body)
            error = {"code": 400, "type": "exceed_context_size_error", "message": "x"}
            return httpx.Response(400, json={"error": error})
        window["bodies"].append(body)
        room = min(room, body["max_tokens"])
        window["rooms"].append(room)
        cut = room < window["need"]
        reply = step(
            call("doc.create_docx", '{"t' if cut else "{}"),
            finish="length" if cut else "tool_calls",
        )
        usage = {"completion_tokens": min(room, window["need"])}
        return httpx.Response(200, json={"choices": [reply], "usage": usage})

    window["inference"] = ProductInference(transport=httpx.MockTransport(handler))
    return window


class Maker(Wide):
    """``Wide`` with a tool that makes a file in place of one of its reads."""

    def __init__(self, executed):
        names = ["web.search", *(f"file.t{number}" for number in range(8))]
        effects = {**dict.fromkeys(names, "R"), "doc.create_docx": "A"}
        Tools.__init__(self, executed, effects)


MAKE = [{"role": "user", "content": "Viết tệp Word tóm tắt hai tệp này"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [2400, 2500, 2700, 2900])
async def test_a_file_is_made_in_a_full_chat(cutting, size):
    """The call has 2,000 tokens to write; the old pairs give way when they leave less."""
    registry = Maker(cutting["executed"])
    messages = [*history(11, size)[:-1], *MAKE]
    await run(cutting, registry, messages=messages, compact=COMPACT)
    assert [name for name, _ in cutting["executed"]] == ["doc.create_docx"]
    assert len(cutting["rooms"]) <= 2


@pytest.mark.asyncio
async def test_the_guess_of_the_tool_list_takes_nothing_from_the_reply(cutting):
    """Only the messages are counted, as before the guess: CORE stops at the window's end."""
    await run(cutting, Wide(cutting["executed"]), messages=history(5, 5000)[:9] + MAKE)
    body = cutting["bodies"][0]
    counted = sum(len(row["content"].encode()) for row in body["messages"]) // 4
    assert body["max_tokens"] > min(4096, CONTEXT_SIZE - counted - 1024) - 200


@pytest.mark.asyncio
@pytest.mark.parametrize("size", range(48000, 66000, 2000))
async def test_a_file_is_made_from_two_attached_files_of_any_size(cutting, size):
    """No size in between leaves the turn without tools; a file cut to fit is named."""
    registry = Maker(cutting["executed"])
    files = [attached("a.txt", size), attached("b.txt", size, "y")]
    result = await run(cutting, registry, messages=MAKE, evidence=files)
    assert [name for name, _ in cutting["executed"]] == ["doc.create_docx"]
    body = cutting["bodies"][-1]
    for name, letter in (("a.txt", "x"), ("b.txt", "y")):
        assert letter * 4000 in text_of(body)
        assert (letter * size not in text_of(body)) == (f"“{name}”" in result.answer)


@pytest.mark.asyncio
async def test_a_cut_call_with_nothing_to_give_up_is_asked_once(cutting):
    cutting["need"] = 5000
    registry = Tools(cutting["executed"], {"doc.create_docx": "A"})
    _, calls, _ = await cutting["inference"].agent_call(
        question(29500),
        tools=[_tool_spec(item) for item in registry.catalog()],
        thinking=False,
        preset="fast",
    )
    assert calls[0]["cut"] is True and len(cutting["bodies"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("preset", ["balanced", "deep"])
async def test_a_level_is_kept_when_no_level_holds_the_files_whole(window, preset):
    """Files that fit whole at no level are cut at the level asked for."""
    registry = Tools(window["executed"], SEARCH, text="b" * 7900)
    hand_over = answer("<tool_call>{}</tool_call>")
    files = [attached("a.txt", 60000), attached("b.txt", 64000, "y")]
    result = await run(window, registry, *searches(1), hand_over, messages=MAKE)
    context, _ = await answered(window, MAKE, preset, result, files)
    assert context["preset_selected"] == preset
    assert context["included_evidence"] == [0, 1, 2]
    assert context["shortened"] == [{"index": 1}, {"index": 2}]
