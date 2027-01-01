"""ADR-250: Balanced and Deep write the final answer once more, with thinking."""

import asyncio
from datetime import datetime, timezone

import httpx
import pytest

import apps.harness.inference as inference_module
from apps.api.runtime.presets import CONTEXT_SIZE
from src.application.services import agent_loop
from src.application.services.agent_loop import AgentLoop
from src.application.services.context_composer import FILES_NOTE_LINE
from test_o3_loop import MESSAGES, Registry, core, tool_call  # noqa: F401

FAST = {"finish_reason": "stop", "message": {"content": "Hạn là ngày 15."}}
THOUGHT = {
    "finish_reason": "stop",
    "message": {"content": "Hạn là ngày 16.", "reasoning_content": "Đọc lại tệp."},
}
CALL = {
    "finish_reason": "tool_calls",
    "message": {"content": "", "tool_calls": [tool_call(1)]},
}


async def run(core, *replies, registry=None, messages=MESSAGES, loop=None, **options):  # noqa: F811
    """One turn over the scripted replies; the events the client would get are kept."""
    core["replies"].extend(replies)
    events = []

    async def on_event(kind, payload):
        events.append((kind, payload))

    core["events"] = events
    agent = AgentLoop(
        core["inference"], registry or Registry(core["executed"]), **(loop or {})
    )
    return await agent.run(messages, on_event=on_event, **options)


def states(core):  # noqa: F811
    return [item["state"] for kind, item in core["events"] if kind == "status"]


def used(core):  # noqa: F811
    """What the last status frame says about the thinking answer."""
    return [item for kind, item in core["events"] if kind == "status"][-1]["used"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "preset, budget, output", [("balanced", 1024, 8192), ("deep", 8192, 16384)]
)
async def test_the_level_thinks_once_about_the_final_answer(
    core,  # noqa: F811
    preset,
    budget,
    output,
):
    result = await run(
        core,
        CALL,
        FAST,
        THOUGHT,
        preset=preset,
        memory="Người dùng ở Huế.",
        instructions="\nXưng em.",
        now=datetime(2026, 12, 30, tzinfo=timezone.utc),
    )
    assert (result.answer, result.final_text, result.exit) == (
        "Hạn là ngày 16.",
        True,
        "final_text",
    )
    tool_step, answer_step, thinking = core["bodies"]
    for body in (tool_step, answer_step):
        assert body["chat_template_kwargs"] == {"enable_thinking": False}
        assert "thinking_budget_tokens" not in body
    assert thinking["chat_template_kwargs"] == {"enable_thinking": True}
    assert thinking["thinking_budget_tokens"] == budget
    assert thinking["max_tokens"] == output
    # The same messages, memory and rules with the tool's result, and no tool to call.
    assert "ở Huế" in thinking["messages"][0]["content"]
    assert thinking["messages"] == answer_step["messages"]
    assert thinking["tools"] == []
    assert states(core) == ["thinking", "thought"] and used(core) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("preset", ["fast", "auto", "unlimited", None])
async def test_every_other_level_keeps_the_first_answer(core, preset):  # noqa: F811
    options = {} if preset is None else {"preset": preset}
    result = await run(core, CALL, FAST, **options)
    assert result.answer == "Hạn là ngày 15."
    assert len(core["bodies"]) == 2 and states(core) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        # The whole answer written inside the thinking block (43 of 256 measured rows).
        {"finish_reason": "stop", "message": {"content": "", "reasoning_content": "x"}},
        {"finish_reason": "length", "message": {"content": "Hạn là"}},
        {
            "finish_reason": "stop",
            "message": {"content": "<tool_call>\n<function=file.search>"},
        },
    ],
)
async def test_a_failed_thinking_answer_keeps_the_first_one(core, reply):  # noqa: F811
    result = await run(core, FAST, reply, preset="balanced")
    assert (result.answer, result.final_text) == ("Hạn là ngày 15.", True)
    assert states(core) == ["thinking", "thought"] and used(core) is False


@pytest.mark.asyncio
async def test_a_core_failure_keeps_the_first_answer(core, monkeypatch):  # noqa: F811
    async def broken(*args, **options):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(core["inference"], "think_answer", broken)
    result = await run(core, FAST, preset="deep")
    assert result.answer == "Hạn là ngày 15." and used(core) is False


@pytest.mark.asyncio
async def test_thinking_stops_before_the_turns_deadline(core, monkeypatch):  # noqa: F811
    async def slow(*args, **options):
        await asyncio.sleep(30)

    monkeypatch.setattr(core["inference"], "think_answer", slow)
    monkeypatch.setattr(agent_loop, "THINKING_RESERVE_SECONDS", 0.5)
    result = await asyncio.wait_for(
        run(core, FAST, preset="deep", loop={"timeout": 1.0}), 5
    )
    assert result.answer == "Hạn là ngày 15."


@pytest.mark.asyncio
async def test_a_long_thought_keeps_the_stream_alive(core, monkeypatch):  # noqa: F811
    """A tunnel closes a stream that says nothing for about 100 s."""

    async def slow(*args, **options):
        await asyncio.sleep(0.3)
        return "Hạn là ngày 16.", False

    monkeypatch.setattr(core["inference"], "think_answer", slow)
    monkeypatch.setattr(agent_loop, "THINKING_PULSE_SECONDS", 0.05)
    result = await run(core, FAST, preset="deep")
    heard = states(core)
    assert result.answer == "Hạn là ngày 16."
    assert heard.count("thinking") > 2 and heard[-1] == "thought"
    await asyncio.sleep(0.15)
    assert states(core) == heard


@pytest.mark.asyncio
async def test_no_time_left_means_no_thinking(core):  # noqa: F811
    result = await run(core, FAST, preset="deep", loop={"timeout": 10})
    assert result.answer == "Hạn là ngày 15."
    assert len(core["bodies"]) == 1
    # The page is told although no "thinking" frame came before.
    assert states(core) == ["thought"] and used(core) is False


@pytest.mark.asyncio
async def test_a_cancelled_turn_is_not_answered(core, monkeypatch):  # noqa: F811
    started = asyncio.Event()

    async def slow(*args, **options):
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(core["inference"], "think_answer", slow)
    task = asyncio.create_task(run(core, FAST, preset="deep"))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_a_turn_that_did_something_is_not_written_twice(core):  # noqa: F811
    """What a file, a program or a saved memory did is told once, by the step that saw it."""
    result = await run(
        core,
        CALL,
        FAST,
        registry=Registry(core["executed"], effect="C"),
        preset="deep",
    )
    assert result.answer == "Hạn là ngày 15."
    assert core["executed"] and len(core["bodies"]) == 2
    # The user chose the level: the page says that it did nothing here.
    assert states(core) == ["thought"] and used(core) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first, kept", [("Hạn là ngày 15.", False), ("Vì " * 90, True)]
)
async def test_a_cut_thought_is_told_and_never_replaces_a_full_answer_by_a_word(
    core,  # noqa: F811
    monkeypatch,
    first,
    kept,
):
    async def cut(*args, **options):
        return "Hạn là ngày 16.", True

    monkeypatch.setattr(core["inference"], "think_answer", cut)
    begin = {"finish_reason": "stop", "message": {"content": first}}
    result = await run(core, begin, preset="balanced")
    assert result.answer == (first if kept else "Hạn là ngày 16.")
    last = [item for kind, item in core["events"] if kind == "status"][-1]
    assert last == (
        {"state": "thought", "used": False}
        if kept
        else {"state": "thought", "used": True, "cut": True}
    )


@pytest.mark.asyncio
async def test_the_level_thinks_also_when_the_steps_are_used_up(core):  # noqa: F811
    result = await run(core, CALL, FAST, THOUGHT, preset="deep", loop={"max_steps": 1})
    assert result.answer.startswith("Hạn là ngày 16.") and result.exit == "budget"
    assert core["bodies"][2]["chat_template_kwargs"] == {"enable_thinking": True}


@pytest.mark.asyncio
async def test_a_question_about_an_attached_file_is_thought_about(core):  # noqa: F811
    """The rewrite keeps the host's line that the file's text is data (ADR-222 §12.6)."""
    result = await run(
        core,
        FAST,
        THOUGHT,
        preset="deep",
        files_note=True,
        evidence=(b"Attached file: hop-dong.txt",),
    )
    first, thinking = (body["messages"][-1]["content"] for body in core["bodies"])
    assert result.answer == "Hạn là ngày 16."
    assert "hop-dong.txt" in thinking and thinking.endswith(FILES_NOTE_LINE)
    assert first == thinking


@pytest.mark.asyncio
async def test_an_answer_after_the_hosts_own_search_is_thought_about(core):  # noqa: F811
    """ADR-246 §9: the host's search only reads, and thinking sees what it found."""

    async def look_up(text):
        return "mức phạt sang tên"

    result = await run(
        core,
        FAST,
        THOUGHT,
        registry=Registry(core["executed"], names=("web.search", "web.fetch")),
        loop={"look_up": look_up},
        preset="balanced",
    )
    assert result.answer == "Hạn là ngày 16."
    assert core["executed"] == [("web.search", {"query": "mức phạt sang tên"})]
    answer_step, thinking = core["bodies"]
    assert thinking["messages"] == answer_step["messages"]
    assert thinking["messages"][-1]["role"] == "tool"


@pytest.mark.asyncio
async def test_an_asked_edit_that_did_not_run_is_left_alone(core):  # noqa: F811
    registry = Registry(core["executed"])
    registry.edit_expected = True
    result = await run(core, FAST, registry=registry, preset="deep", files_note=True)
    assert result.answer == "Hạn là ngày 15." and len(core["bodies"]) == 1


@pytest.mark.asyncio
async def test_a_turn_the_host_had_to_remind_is_left_alone(core):  # noqa: F811
    """The reminder names a tool; a rewrite without tools would answer the reminder."""
    asked = [{"role": "user", "content": "Tóm tắt https://example.com/bai-viet"}]
    result = await run(
        core,
        FAST,
        FAST,
        registry=Registry(core["executed"], names=("web.fetch",)),
        messages=asked,
        preset="deep",
    )
    assert result.answer.startswith("Hạn là ngày 15.") and len(core["bodies"]) == 2


@pytest.mark.asyncio
async def test_a_saved_memory_is_told_once(core, monkeypatch):  # noqa: F811
    async def saved(*args, **options):
        return True

    monkeypatch.setattr(AgentLoop, "_o3_presave_memory", saved)
    result = await run(core, FAST, preset="deep")
    assert result.answer == "Hạn là ngày 15." and len(core["bodies"]) == 1


@pytest.mark.asyncio
async def test_an_answer_beside_a_refused_call_is_left_alone(core):  # noqa: F811
    beside = {
        "finish_reason": "tool_calls",
        "message": {"content": "Hạn là ngày 15.", "tool_calls": [tool_call(2)]},
    }
    result = await run(core, CALL, beside, preset="deep")
    assert result.answer == "Hạn là ngày 15." and len(core["bodies"]) == 2


def history(tokens):
    """An earlier exchange of about ``tokens`` tokens, then the question."""
    return [
        {"role": "user", "content": "a" * tokens * 4},
        {"role": "assistant", "content": "Đã đọc."},
        *MESSAGES,
    ]


@pytest.mark.asyncio
async def test_deep_thinks_at_the_smaller_budget_when_the_history_would_be_cut(
    core,  # noqa: F811
):
    """Deep must keep 8,704 tokens free; dropping the history for them answers less."""
    messages = history(CONTEXT_SIZE - 7000)
    result = await run(core, FAST, THOUGHT, messages=messages, preset="deep")
    assert result.answer == "Hạn là ngày 16."
    first, thinking = core["bodies"]
    assert thinking["thinking_budget_tokens"] == 1024
    assert thinking["messages"] == first["messages"] and len(first["messages"]) == 4


@pytest.mark.asyncio
async def test_one_long_message_is_thought_about_at_the_smaller_budget(core):  # noqa: F811
    """With no history to drop, the larger level overflows instead of trimming."""
    messages = [{"role": "user", "content": "a" * (CONTEXT_SIZE - 7000) * 4}]
    result = await run(core, FAST, THOUGHT, messages=messages, preset="deep")
    assert result.answer == "Hạn là ngày 16."
    assert core["bodies"][1]["thinking_budget_tokens"] == 1024


@pytest.mark.asyncio
async def test_no_room_for_any_thinking_keeps_the_first_answer(core):  # noqa: F811
    messages = history(CONTEXT_SIZE - 1800)
    result = await run(core, FAST, messages=messages, preset="deep")
    assert result.answer == "Hạn là ngày 15."
    assert len(core["bodies"]) == 1


@pytest.mark.asyncio
async def test_evidence_the_first_step_read_is_never_left_out(core):  # noqa: F811
    """An attached file that fits only without the larger budget is not dropped for it."""
    evidence = (b"b" * 60000, b"c" * 36000)
    result = await run(core, FAST, THOUGHT, preset="deep", evidence=evidence)
    first, thinking = core["bodies"]
    assert thinking["thinking_budget_tokens"] == 1024
    assert thinking["messages"] == first["messages"]
    assert result.answer == "Hạn là ngày 16."


def test_the_levels_agree():
    assert set(inference_module.THINKING_LEVELS) == agent_loop.THINKING_PRESETS


@pytest.mark.asyncio
@pytest.mark.parametrize("preset, most", [("auto", 4096), ("unlimited", 13_500)])
async def test_only_unlimited_writes_past_the_limit_of_a_fast_step(core, preset, most):  # noqa: F811
    """Its answer was cut at 4,096 tokens and written again; the time left is its limit now."""
    result = await run(core, FAST, preset=preset, loop={"timeout": 300})
    (body,) = core["bodies"]
    assert most - 100 <= body["max_tokens"] <= most
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert result.answer == "Hạn là ngày 15."


@pytest.mark.asyncio
async def test_a_long_step_keeps_the_stream_alive(core, monkeypatch):  # noqa: F811
    async def slow(*args, **options):
        await asyncio.sleep(0.3)
        return "Hạn là ngày 15.", [], {}

    monkeypatch.setattr(core["inference"], "agent_call", slow)
    monkeypatch.setattr(agent_loop, "THINKING_PULSE_SECONDS", 0.05)
    await run(core, preset="unlimited")
    assert states(core).count("writing") >= 3
