"""Cut steps, calls that did not run, reminders and spent time in the O3 loop (ADR-212 §16)."""

import asyncio
import json
import logging

import httpx
import pytest

from apps.api.runtime.presets import CONTEXT_SIZE
from apps.harness.inference import IncompleteCompletion, holds_less, tool_tokens
from src.application.ports.inference import InferenceFailure
from src.application.services.agent_loop import (
    AgentError,
    AgentLoop,
    next_catalog_o3,
)
from test_o3_loop import MESSAGES, Registry, Spec, core  # noqa: F401

COMPACT = {"summary": None, "covered_pairs": 0}


def call(name="file.search", arguments='{"query": "hạn"}'):
    return {
        "id": "call_1",
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def step(*calls, content="", finish="tool_calls"):
    return {
        "finish_reason": finish,
        "message": {"content": content, "tool_calls": list(calls)},
    }


def answer(content="Hạn là ngày 15."):
    return {"finish_reason": "stop", "message": {"content": content}}


class Tools(Registry):
    """Tools with their own effects; ``text`` is what every tool returns."""

    def __init__(self, executed, effects, text="row"):
        super().__init__(executed, names=tuple(effects))
        self.effects, self.text = effects, text

    def catalog(self):
        return [
            {**item, "effect": self.effects[item["name"]]} for item in super().catalog()
        ]

    def get(self, name):
        return Spec(name, self.effects[name]) if name in self.effects else None

    async def execute(self, name, args):
        await super().execute(name, args)
        return type("R", (), {"text": self.text, "truncated": False})()


async def run(core, registry, *replies, messages=MESSAGES, loop=None, **options):  # noqa: F811
    core["replies"].extend(replies)
    events = core["events"] = []

    async def on_event(kind, payload):
        events.append((kind, payload))

    agent = AgentLoop(core["inference"], registry, **(loop or {}))
    return await agent.run(messages, on_event=on_event, **options)


def tool_rows(body):
    return [row for row in body["messages"] if row["role"] == "tool"]


# --- 1. what did not run is told ----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "finish, note",
    [("length", "reached its output limit"), ("tool_calls", "valid JSON object")],
)
async def test_an_unreadable_call_is_told_and_its_preamble_is_no_answer(
    core,  # noqa: F811
    finish,
    note,
):
    result = await run(
        core,
        Registry(core["executed"]),
        step(
            call(arguments='{"query": "hạn'),
            content="Tôi sẽ tìm trong tệp…",
            finish=finish,
        ),
        step(call()),
        answer(),
    )
    assert result.answer == "Hạn là ngày 15."
    assert core["executed"] == [("file.search", {"query": "hạn"})]
    (told,) = tool_rows(core["bodies"][1])
    assert note in told["content"] and told["tool_call_id"] == "0.0"
    resent = core["bodies"][1]["messages"][-2]["tool_calls"][0]["function"]
    # The host never fills in the arguments the model did not finish.
    assert resent == {"name": "file.search", "arguments": "{}"}
    assert "Tôi sẽ tìm" not in json.dumps(core["bodies"][1], ensure_ascii=False)
    assert result.observations[0].code == "invalid_tool_args"


@pytest.mark.asyncio
async def test_two_unreadable_steps_end_without_the_preamble(core):  # noqa: F811
    cut = step(call(arguments="{"), content="Tôi sẽ tìm…", finish="length")
    result = await run(core, Registry(core["executed"]), cut, cut)
    assert (result.answer, result.exit) == ("", "repeat")
    assert core["executed"] == [] and len(core["bodies"]) == 2


@pytest.mark.asyncio
async def test_an_unreadable_call_of_an_unknown_tool_never_reaches_the_request(core):  # noqa: F811
    """The seal refuses a resent call whose name is not a tool name."""
    result = await run(
        core,
        Registry(core["executed"]),
        step(call("Tên lạ", "{"), content="Tôi sẽ tìm…"),
        answer(),
    )
    assert result.answer == "Hạn là ngày 15."
    assert tool_rows(core["bodies"][1]) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name, effect",
    [("code.run", "C"), ("workspace.write", "W"), ("mcp.notes.add", "A")],
)
async def test_a_cut_step_makes_and_changes_nothing(core, name, effect):  # noqa: F811
    """A complete call beside the cut one: no file, no edit and no approval card."""
    registry = Tools(core["executed"], {name: effect})
    result = await run(
        core, registry, step(call(name), content="Đây là", finish="length"), answer()
    )
    assert result.answer == "Hạn là ngày 15." and core["executed"] == []
    assert result.observations[0].state == "rejected"
    (told,) = tool_rows(core["bodies"][1])
    assert "NOT RUN" in told["content"] and "output limit" in told["content"]


@pytest.mark.asyncio
async def test_a_file_refused_in_a_cut_step_is_made_when_called_again(core):  # noqa: F811
    registry = Tools(core["executed"], {"file.create_md": "A"})
    await run(
        core,
        registry,
        step(call("file.create_md"), finish="length"),
        step(call("file.create_md")),
        answer("Đã tạo tệp."),
    )
    # The same arguments again are no repeat: the first call never ran.
    assert [name for name, _ in core["executed"]] == ["file.create_md"]
    assert "NOT RUN" in tool_rows(core["bodies"][1])[0]["content"]


@pytest.mark.asyncio
async def test_a_file_refused_in_a_cut_step_is_still_due(core):  # noqa: F811
    """The refused call did not make it, so a model that only writes text is reminded."""
    registry = Tools(core["executed"], {"file.create_md": "A"})
    result = await run(
        core,
        registry,
        step(call("file.create_md"), finish="length"),
        answer("Đã tạo tệp."),
        step(call("file.create_md")),
        answer("Tệp đã xong."),
    )
    assert result.answer == "Tệp đã xong." and len(core["executed"]) == 1
    reminder = core["bodies"][2]["messages"][-1]
    assert reminder["role"] == "user" and "file.create_md" in reminder["content"]


@pytest.mark.asyncio
async def test_a_complete_read_of_a_cut_step_runs_and_the_cut_is_told(core, caplog):  # noqa: F811
    caplog.set_level(logging.INFO)
    await run(core, Registry(core["executed"]), step(call(), finish="length"), answer())
    (told,) = tool_rows(core["bodies"][1])
    assert core["executed"] and "row" in told["content"]
    # The host's words stand outside the untrusted result.
    assert "output limit" in told["content"].split("</tool_result>")[1]
    assert "product_agent_call_cut calls=1" in caplog.text


@pytest.mark.asyncio
async def test_a_read_runs_beside_the_cut_file_call(core):  # noqa: F811
    registry = Tools(
        core["executed"], {"web.search": "R", "file.create_md": "A"}, text="nguồn"
    )
    await run(
        core,
        registry,
        step(call("web.search"), call("file.create_md", '{"a": "'), finish="length"),
        step(call("file.create_md")),
        answer("Đã tạo tệp."),
    )
    assert [name for name, _ in core["executed"]] == ["web.search", "file.create_md"]
    rows = {row["tool_call_id"]: row["content"] for row in tool_rows(core["bodies"][1])}
    assert "nguồn" in rows["0.0"] and "output limit" not in rows["0.0"]
    assert "output limit" in rows["0.1"]
    offered = [item["function"]["name"] for item in core["bodies"][1]["tools"]]
    assert "file.create_md" in offered


def test_a_refused_creation_is_still_offered_after_a_read():
    catalog = [
        {"name": "web.search", "effect": "R"},
        {"name": "file.create_md", "effect": "A"},
    ]
    read = {"tool": "web.search", "state": "completed", "observation": "x"}

    def offered(state):
        made = {"tool": "file.create_md", "state": state}
        return {item["name"] for item in next_catalog_o3(catalog, [made, read])}

    assert "file.create_md" in offered("rejected")
    # A creation that ran and failed may have acted: never offered again.
    assert "file.create_md" not in offered("failed")


@pytest.mark.asyncio
async def test_calls_beyond_the_third_are_told(core):  # noqa: F811
    calls = [call(arguments=json.dumps({"query": str(n)})) for n in range(5)]
    await run(core, Registry(core["executed"]), step(*calls), answer())
    assert len(core["executed"]) == 3
    rows = tool_rows(core["bodies"][1])
    assert len(rows) == 3
    assert ["2 more calls" in row["content"] for row in rows] == [False, False, True]


@pytest.mark.asyncio
async def test_a_whole_step_carries_no_host_note(core):  # noqa: F811
    calls = [call(arguments=json.dumps({"query": str(n)})) for n in range(3)]
    await run(core, Registry(core["executed"]), step(*calls), answer())
    assert all(
        row["content"].endswith("</tool_result>")
        for row in tool_rows(core["bodies"][1])
    )
    assert "[Host]" not in json.dumps(core["bodies"][1]["messages"])


# --- 2. and 3. room for the tool list, and old messages left out -----------------------------------


def history(pairs, tokens):
    """``pairs`` earlier exchanges of about ``tokens`` tokens each, then the question."""
    rows = []
    for number in range(pairs):
        rows += [
            {"role": "user", "content": f"cũ {number} " + "a" * tokens * 4},
            {"role": "assistant", "content": "Đã đọc."},
        ]
    return [*rows, *MESSAGES]


@pytest.mark.asyncio
async def test_the_tool_list_has_its_room_in_the_window(core):  # noqa: F811
    """The template adds the list to the prompt after the messages were counted."""
    registry = Registry(core["executed"])
    tools = 3 * [registry.catalog()[0]]
    tools = [
        {
            "type": "function",
            "function": {
                "name": "file.search",
                "description": "d" * 1000,
                "parameters": {},
            },
        }
        for _ in tools
    ]
    messages = history(2, (CONTEXT_SIZE - 1500) // 2)
    core["replies"] += [answer(), answer()]
    _, _, bare = await core["inference"].agent_call(messages, tools=[], thinking=False)
    _, _, report = await core["inference"].agent_call(
        messages, tools=tools, thinking=False
    )
    assert bare["trimmed_messages"] == 0 and report["trimmed_messages"] == 2
    assert tool_tokens(tools) > 1000 and tool_tokens([]) == 0
    assert report["input_tokens"] + core["bodies"][1]["max_tokens"] <= CONTEXT_SIZE


def big_tools(count=3, size=2000):
    return [
        {
            "type": "function",
            "function": {
                "name": f"file.t{number}",
                "description": "d" * size,
                "parameters": {},
            },
        }
        for number in range(count)
    ]


@pytest.mark.asyncio
async def test_a_long_question_is_not_refused_for_the_guessed_tool_room(core):  # noqa: F811
    """Only the current turn is left: CORE decides, not a guess that is too high."""
    tools = big_tools()
    room = CONTEXT_SIZE - 1200 - tool_tokens(tools) // 2
    core["replies"].append(answer())
    text, _, report = await core["inference"].agent_call(
        [{"role": "user", "content": "a" * room * 4}], tools=tools, thinking=False
    )
    assert text and report["retained_messages"] >= 1


def test_only_a_request_that_holds_less_is_refused():
    # The rows as the composer writes them, not bare indices.
    both = [{"index": 0, "sha256": "a"}, {"index": 1, "sha256": "b"}]
    before = dict(retained_messages=5, trimmed_messages=2, included_evidence=both)
    more = dict(retained_messages=7, trimmed_messages=0, included_evidence=both)
    assert not holds_less(before, before) and not holds_less(more, before)
    assert holds_less(before, more)
    assert holds_less({**before, "included_evidence": both[:1]}, before)


@pytest.mark.asyncio
async def test_a_window_filled_by_results_is_answered_from_them(core, monkeypatch):  # noqa: F811
    registry = Tools(core["executed"], {"web.search": "R"})
    original, calls = core["inference"].agent_call, []

    async def full(*args, **options):
        calls.append(1)
        if len(calls) > 1:
            raise InferenceFailure("full", code="context_overflow", status_code=422)
        return await original(*args, **options)

    monkeypatch.setattr(core["inference"], "agent_call", full)
    result = await run(core, registry, *searches(1))
    assert (result.answer, result.exit, len(result.observations)) == ("", "budget", 1)


def notices(core):  # noqa: F811
    return [payload for kind, payload in core["events"] if kind == "notice"]


def searches(count):
    return [
        step(call("web.search", json.dumps({"query": str(n)}))) for n in range(count)
    ]


@pytest.mark.asyncio
async def test_old_messages_pushed_out_by_results_are_told_once(core):  # noqa: F811
    registry = Tools(core["executed"], {"web.search": "R"}, text="b" * 8000)
    result = await run(
        core,
        registry,
        *searches(3),
        answer(),
        messages=history(4, 7600),
        compact=COMPACT,
    )
    assert result.answer == "Hạn là ngày 15."
    assert notices(core) == [{"kind": "host_notice", "code": "history_left_out"}]
    # The turn's own results all stay.
    assert len(tool_rows(core["bodies"][-1])) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pairs, options", [(2, {"compact": COMPACT}), (15, {}), (0, {"compact": COMPACT})]
)
async def test_nothing_is_told_when_no_pair_was_pushed_out(core, pairs, options):  # noqa: F811
    """Tool rows are no pairs, and the 11-pair window without compaction is no loss of a turn."""
    registry = Tools(core["executed"], {"web.search": "R"})
    await run(
        core,
        registry,
        *searches(2),
        answer(),
        messages=history(pairs, 10),
        **options,
    )
    assert notices(core) == []


@pytest.mark.asyncio
async def test_the_dropped_pairs_do_not_count_the_turns_own_rows(core):  # noqa: F811
    messages = history(3, 10) + [
        {"role": "assistant", "content": "", "tool_calls": [{**call(), "id": "0.0"}]},
        {"role": "tool", "content": "row", "tool_call_id": "0.0"},
    ]
    core["replies"].append(answer())
    _, _, report = await core["inference"].agent_call(
        messages, tools=[], thinking=False, compact=COMPACT
    )
    assert report["fallback_dropped_pairs"] == 0


# --- 4. a reminder does not start a new turn --------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "draft", ["Đây là nội dung báo cáo.", "Tôi cần thêm thông tin."]
)
async def test_a_reminder_after_a_search_keeps_what_was_found(core, draft):  # noqa: F811
    registry = Tools(
        core["executed"], {"web.search": "R", "doc.create_docx": "A"}, text="giá 42"
    )
    asked = {"role": "user", "content": "Tìm giá rồi viết tệp Word"}
    result = await run(
        core,
        registry,
        step(call("web.search")),
        answer(draft),
        step(call("doc.create_docx")),
        answer("Đã tạo tệp."),
        messages=[*history(12, 10)[:-1], asked],
    )
    assert result.answer == "Đã tạo tệp."
    rows = core["bodies"][2]["messages"]
    own = next(i for i, row in enumerate(rows) if row["content"] == asked["content"])
    assert [row["role"] for row in rows[own:]] == [
        "user",
        "assistant",
        "tool",
        "assistant",
        "user",
    ]
    assert "giá 42" in rows[own + 2]["content"]
    assert rows[own + 3]["content"] == draft
    assert rows[-1]["content"].startswith("[Host]")
    # Eleven old pairs, as for any other step.
    assert own == 1 + 22


@pytest.mark.asyncio
async def test_a_full_window_drops_old_pairs_and_never_the_reminded_turn(core):  # noqa: F811
    registry = Tools(
        core["executed"],
        {"web.search": "R", "doc.create_docx": "A"},
        text="giá 42 " + "b" * 7000,
    )
    await run(
        core,
        registry,
        step(call("web.search")),
        answer("Đây là nội dung báo cáo."),
        answer("Tôi không tạo được."),
        messages=history(2, 15000),
        compact=COMPACT,
    )
    rows = core["bodies"][2]["messages"]
    text = json.dumps(rows, ensure_ascii=False)
    assert MESSAGES[0]["content"] in text and "giá 42" in text
    assert "cũ 0" not in text and len(notices(core)) == 1


# --- 5. spent time ------------------------------------------------------------------------------------


def slow_after(core, monkeypatch, steps, seconds=5):  # noqa: F811
    """The model answers ``steps`` steps at once, then does not come back in time."""
    first, count = core["inference"].agent_call, [0]

    async def agent_call(*args, **options):
        count[0] += 1
        if count[0] > steps:
            await asyncio.sleep(seconds)
        return await first(*args, **options)

    monkeypatch.setattr(core["inference"], "agent_call", agent_call)


@pytest.mark.asyncio
async def test_spent_time_answers_from_the_finished_steps(core, monkeypatch):  # noqa: F811
    slow_after(core, monkeypatch, 1)
    clock = asyncio.get_running_loop()
    started = clock.time()
    result = await run(
        core, Registry(core["executed"]), step(call()), loop={"timeout": 1.0}
    )
    # The last answer did not come back either: the caller writes one, with the host's line.
    assert (result.answer, result.exit, result.final_text) == ("", "budget", False)
    assert [item.state for item in result.observations] == ["completed"]
    assert "đã hết thời gian cho phép" in result.closing("Hạn là ngày 15.")
    # Some of the time is left for the answer.
    assert clock.time() - started < 0.98


class Failing(Registry):
    """A registry whose every tool fails."""

    async def execute(self, name, args):
        raise RuntimeError("boom")


@pytest.mark.asyncio
async def test_a_model_that_never_comes_back_is_agent_timeout(core, monkeypatch):  # noqa: F811
    slow_after(core, monkeypatch, 0)
    with pytest.raises(AgentError) as raised:
        await run(core, Registry(core["executed"]), loop={"timeout": 0.2})
    assert (raised.value.code, raised.value.status) == ("agent_timeout", 504)


@pytest.mark.asyncio
@pytest.mark.parametrize("spent", ["steps", "time"])
async def test_a_turn_of_failed_steps_is_answered_and_says_so(
    core,  # noqa: F811
    monkeypatch,
    spent,
):
    """An error in place of an answer helped nobody (2026-12-31)."""
    options = {"max_steps": 1}
    replies = [step(call()), answer("Thường là 30 ngày.")]
    if spent == "time":
        first, count = core["inference"].agent_call, [0]

        async def agent_call(*args, **given):
            count[0] += 1
            if count[0] == 2:
                await asyncio.sleep(5)
            return await first(*args, **given)

        monkeypatch.setattr(core["inference"], "agent_call", agent_call)
        options = {"timeout": 1.0}
    result = await run(core, Failing(core["executed"]), *replies, loop=options)
    assert result.answer.startswith(
        "Thường là 30 ngày.\n\n**Lưu ý:** các công cụ gọi trong lượt"
    )
    assert (result.final_text, result.exit) == (True, "budget")
    last = core["bodies"][-1]
    assert last["tools"] == [] and "Every step of this turn failed" in str(last)


@pytest.mark.asyncio
async def test_a_turn_that_used_its_steps_answers_from_every_result(core):  # noqa: F811
    """The model reads all results (the route keeps four) and why it stops; the user too."""

    class Rows(Registry):
        async def execute(self, name, args):
            text = f"kết quả {next(iter(args.values()))}"
            return type("R", (), {"text": text, "truncated": False})()

    urls = [f"https://example.com/public/{n}" for n in range(3)]
    calls = [call("web.fetch", json.dumps({"url": url})) for url in urls]
    calls += [
        call("web.search", json.dumps({"query": word})) for word in ("hạn", "giá")
    ]
    for number, item in enumerate(calls):
        item["id"] = f"call_{number}"
    result = await run(
        core,
        Rows(core["executed"], names=("web.search", "web.fetch")),
        step(*calls[3:]),
        step(*calls[:3]),
        answer("Hạn là ngày 15."),
        messages=[{"role": "user", "content": "So giá với " + " ".join(urls)}],
        loop={"max_steps": 2},
    )
    last = core["bodies"][-1]
    rows = " ".join(row["content"] for row in tool_rows(last))
    assert all(f"kết quả {name}" in rows for name in ("hạn", "giá", *urls))
    assert "all its steps are used" in str(last["messages"]) and last["tools"] == []
    assert result.answer.startswith("Hạn là ngày 15.") and result.final_text
    assert "đã dùng hết số bước cho phép" in result.answer


@pytest.mark.asyncio
async def test_an_answer_the_caller_writes_gets_the_same_checks(core):  # noqa: F811
    """The search failed, then the step was cut: the route's answer still says so."""

    class Offline(Failing):
        names = ("web.search",)

    result = await run(
        core,
        Offline(core["executed"], names=("web.search",)),
        step(call("web.search")),
        {"finish_reason": "length", "message": {"content": ""}},
        loop={"incomplete": (IncompleteCompletion,)},
    )
    assert (result.exit, result.final_text) == ("incomplete", False)
    assert "tìm trên web không thành công" in result.closing("Giá là 5 triệu.")
    assert result.closing("") == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("app, told", [("mail.search", True), ("file.search", False)])
async def test_a_long_result_of_a_connected_app_is_told(core, app, told):  # noqa: F811
    """Half a list of mails looked like all of them; files have lines of their own."""
    registry = Tools(core["executed"], {app: "R"}, text="thư " * 9000)
    registry.connected = lambda name: name == "mail.search"
    result = await run(core, registry, step(call(app)), answer("Có 3 thư."))
    assert ("ứng dụng đã kết nối dài quá mức" in result.answer) is told


@pytest.mark.asyncio
async def test_a_cancelled_turn_is_not_answered_when_its_time_is_spent(core):  # noqa: F811
    cancel = asyncio.Event()

    class Cancelling(Registry):
        async def execute(self, name, args):
            cancel.set()
            return await super().execute(name, args)

    with pytest.raises(AgentError) as raised:
        await run(
            core,
            Cancelling(core["executed"], delay=0.3),
            step(call()),
            loop={"timeout": 0.31},
            cancel=cancel,
        )
    assert raised.value.code == "agent_cancelled"


# --- 6. the size of the thinking ------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message, predicted, line",
    [
        ({"content": "a" * 100, "reasoning_content": "b" * 900}, 1200, (1080, 1)),
        ({"content": "a" * 500, "reasoning_content": "b" * 500}, 400, (200, 0)),
        # The whole output inside the thinking block: the step fails, the size is still told.
        ({"content": "", "reasoning_content": "b" * 900}, 1024, (1024, 1)),
        ({"content": "a" * 100}, 1200, None),
        ({"content": "a", "reasoning_content": "b"}, None, None),
    ],
)
async def test_the_thinking_size_is_logged_without_its_text(
    core,  # noqa: F811
    monkeypatch,
    caplog,
    message,
    predicted,
    line,
):
    caplog.set_level(logging.INFO)
    reply = {"choices": [{"finish_reason": "stop", "message": message}]}
    if predicted is not None:
        reply["timings"] = {"predicted_n": predicted}
    core["inference"].transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json=reply)
    )
    report = {"retained_messages": 2, "trimmed_messages": 0, "included_evidence": []}
    try:
        _, cut = await core["inference"].think_answer(
            MESSAGES, preset="balanced", report=report
        )
        assert cut is bool(line and line[1])
    except Exception as error:
        assert message["content"] == "", error
    lines = [
        item.getMessage()
        for item in caplog.records
        if "product_agent_call_thinking" in item.getMessage()
    ]
    expected = (
        "product_agent_call_thinking preset=balanced estimated_tokens=%d budget=1024 "
        "used_up=%d"
    )
    assert lines == ([] if line is None else [expected % line])
    assert "bbbb" not in caplog.text
