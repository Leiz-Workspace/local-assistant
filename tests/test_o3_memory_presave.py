"""ADR-212 Amendment 2: on O3 the host saves an explicit request to remember before step 0."""

import asyncio
import json
import re

import pytest

from src.application.services.agent_loop import HOST_CALL_ID, AgentError, AgentLoop
from src.application.services.creation_intent import memory_fact, memory_intent
from src.application.services.harness_memory import HarnessMemoryStore
from src.application.services.tool_registry import MEMORY_SAVED_TEXT
from tests.test_agent_memory_auto import registry_for
from tests.test_o3_loop import core  # noqa: F401

OWNER = "Nhớ phải tự phân tích để chọn dùng skill gì chứ không để tôi tự gọi skill"
FACT = "Phải tự phân tích để chọn dùng skill gì chứ không để tôi tự gọi skill."
PLAIN = "Tóm tắt giúp mình tệp đã giữ"
ANSWER = {"finish_reason": "stop", "message": {"content": "Đã ghi nhớ."}}


@pytest.fixture
def store(tmp_path):
    return HarnessMemoryStore(tmp_path)


def registry(store, text=OWNER, **options):
    """A real ToolRegistry wired like routes.py: memory_fact from the owner's own message."""
    options.setdefault("user_texts", (text,))
    built, _ = registry_for(store, fact=memory_fact(text), **options)
    return built


async def run_o3(inference, reg, text=OWNER, **options):
    events = []

    async def on_event(kind, payload):
        events.append((kind, payload))

    loop_options = {
        key: options.pop(key)
        for key in ("mode", "max_steps", "incomplete")
        if key in options
    }
    loop = AgentLoop(
        inference,
        reg,
        engine="o3",
        decision_only=True,
        **loop_options,
    )
    result = await loop.run(
        [{"role": "user", "content": text}], on_event=on_event, **options
    )
    return result, events


def tool_names(body):
    return [item["function"]["name"] for item in body["tools"]]


def host_rows(body):
    return [
        message
        for message in body["messages"]
        if message.get("tool_call_id") == HOST_CALL_ID
        or any(
            call.get("id") == HOST_CALL_ID for call in message.get("tool_calls") or ()
        )
    ]


def test_the_host_call_id_passes_the_seal_and_the_web_client():
    """The seal and agent.js accept the id, and no model call can use the same one."""
    from pathlib import Path

    from src.application.services.agent_loop import MAX_CALLS_PER_STEP
    from src.infrastructure.inference.core_request_seal import TOOL_CALL_ID

    assert TOOL_CALL_ID.match(HOST_CALL_ID)
    root = Path(__file__).resolve().parents[1]
    source = (root / "apps/harness/static/aevra/agent.js").read_text(encoding="utf-8")
    (pattern,) = re.findall(r"^const CALL_ID = /(.+)/;$", source, re.MULTILINE)
    assert re.match(pattern, HOST_CALL_ID)
    step, position = HOST_CALL_ID.split(".")
    assert int(position) >= MAX_CALLS_PER_STEP


def test_the_owner_sentence_gives_the_fact_the_host_saves():
    assert memory_intent(OWNER) is True
    assert memory_fact(OWNER) == FACT
    assert memory_fact(PLAIN) is None


@pytest.mark.asyncio
async def test_an_untainted_turn_saves_once_before_step_zero(core, store):  # noqa: F811
    core["replies"].append(ANSWER)
    reg = registry(store)
    result, events = await run_o3(core["inference"], reg)
    assert result.answer == "Đã ghi nhớ."
    assert [(step["index"], step["tool"], step["state"]) for step in result.steps] == [
        (HOST_CALL_ID, "memory.remember", "completed")
    ]
    assert result.observations[0].memory["type"] == "saved"
    assert result.observations[0].memory["undoable"] is True
    entries = store.view(reg.owner).entries
    assert [(entry["text"], entry["origin"]) for entry in entries] == [
        (FACT, "explicit")
    ]
    # The single CORE call came after the save and reads it as a completed call.
    (body,) = core["bodies"]
    call_row, result_row = host_rows(body)
    assert call_row["role"] == "assistant"
    assert json.loads(call_row["tool_calls"][0]["function"]["arguments"]) == {
        "text": FACT,
        "approved": False,
    }
    assert result_row["role"] == "tool" and MEMORY_SAVED_TEXT in result_row["content"]
    assert "memory.remember" not in tool_names(body)
    # The UI sees the host's call and its result before the answer.
    assert [kind for kind, _ in events[:2]] == ["tool_call", "tool_result"]
    assert events[0][1]["index"] == HOST_CALL_ID


@pytest.mark.asyncio
async def test_a_tainted_turn_only_proposes(core, store):  # noqa: F811
    core["replies"].append(ANSWER)
    reg = registry(store, attachments=1)
    result, _ = await run_o3(core["inference"], reg)
    assert result.observations[0].memory["type"] == "proposed"
    view = store.view(reg.owner)
    assert view.entries == ()
    assert len(view.proposals) == 1


@pytest.mark.asyncio
async def test_propose_mode_stops_for_approval_before_any_core_call(
    core,  # noqa: F811
    store,
):
    reg = registry(store)
    with pytest.raises(AgentError) as raised:
        await run_o3(core["inference"], reg, mode="propose")
    assert raised.value.code == "approval_required"
    assert raised.value.steps == [
        {
            "index": HOST_CALL_ID,
            "tool": "memory.remember",
            "state": "rejected",
            "code": "approval_required",
        }
    ]
    assert core["bodies"] == []
    assert store.view(reg.owner).entries == ()


@pytest.mark.asyncio
async def test_a_second_memory_remember_from_the_model_is_never_run(
    core,  # noqa: F811
    store,
):
    again = {
        "id": "call_1",
        "type": "function",
        "function": {
            "name": "memory.remember",
            "arguments": json.dumps({"text": "Tự chọn skill.", "approved": False}),
        },
    }
    core["replies"].append(
        {"finish_reason": "stop", "message": {"content": "", "tool_calls": [again]}}
    )
    core["replies"].append(ANSWER)
    reg = registry(store)
    result, _ = await run_o3(core["inference"], reg)
    assert [(step["tool"], step["state"]) for step in result.steps] == [
        ("memory.remember", "completed"),
        ("memory.remember", "rejected"),
    ]
    assert result.observations[1].code == "agent_unknown_tool"
    assert len(store.view(reg.owner).entries) == 1
    assert all("memory.remember" not in tool_names(body) for body in core["bodies"])


@pytest.mark.asyncio
async def test_without_a_fact_the_core_requests_keep_every_byte(
    core,  # noqa: F811
    store,
    monkeypatch,
):
    """memory_fact None: no host step, and the bodies equal those of a loop without it."""
    core["replies"].append(ANSWER)
    plain = registry(store, text=PLAIN)
    assert plain.memory_fact is None
    result, _ = await run_o3(core["inference"], plain, text=PLAIN)
    assert result.steps == [] and store.view(plain.owner).entries == ()
    measured = core["bodies"].pop()

    async def absent(self, *args, **kwargs):
        return False

    monkeypatch.setattr(AgentLoop, "_o3_presave_memory", absent)
    core["replies"].append(ANSWER)
    await run_o3(core["inference"], registry(store, text=PLAIN), text=PLAIN)
    baseline = core["bodies"].pop()
    assert json.dumps(measured, sort_keys=True) == json.dumps(baseline, sort_keys=True)
    assert host_rows(measured) == []
    assert "memory.remember" in tool_names(measured)


@pytest.mark.asyncio
async def test_a_fact_turn_changes_only_the_host_rows_and_the_offered_save(
    core,  # noqa: F811
    store,
    monkeypatch,
):
    """The bytes that change on a memory_fact turn: two host rows, memory.remember gone."""
    core["replies"].append(ANSWER)
    await run_o3(core["inference"], registry(store))
    saved = core["bodies"].pop()

    async def absent(self, *args, **kwargs):
        return False

    monkeypatch.setattr(AgentLoop, "_o3_presave_memory", absent)
    core["replies"].append(ANSWER)
    await run_o3(core["inference"], registry(store))
    before = core["bodies"].pop()
    rows = host_rows(saved)
    assert len(rows) == 2
    assert [m for m in saved["messages"] if m not in rows] == before["messages"]
    assert saved["tools"] == [
        item
        for item in before["tools"]
        if item["function"]["name"] != "memory.remember"
    ]
    rest = {
        key: value for key, value in saved.items() if key not in {"messages", "tools"}
    }
    assert rest == {
        key: value for key, value in before.items() if key not in {"messages", "tools"}
    }


@pytest.mark.asyncio
async def test_cancellation_before_the_host_step_saves_nothing(core, store):  # noqa: F811
    reg = registry(store)
    cancel = asyncio.Event()
    cancel.set()
    with pytest.raises(AgentError) as raised:
        await run_o3(core["inference"], reg, cancel=cancel)
    assert raised.value.code == "agent_cancelled"
    assert core["bodies"] == []
    assert store.view(reg.owner).entries == ()


@pytest.mark.asyncio
async def test_cancellation_after_the_host_step_keeps_the_undoable_save(
    core,  # noqa: F811
    store,
):
    reg = registry(store)
    cancel = asyncio.Event()
    original = reg.execute

    async def execute(name, args):
        result = await original(name, args)
        cancel.set()
        return result

    reg.execute = execute
    with pytest.raises(AgentError) as raised:
        await run_o3(core["inference"], reg, cancel=cancel)
    assert raised.value.code == "agent_cancelled"
    assert core["bodies"] == []
    (entry,) = store.view(reg.owner).entries
    assert entry["origin"] == "explicit"


@pytest.mark.asyncio
async def test_a_task_cancelled_inside_the_host_step_propagates(
    core,  # noqa: F811
    store,
):
    reg = registry(store)

    async def execute(name, args):
        raise asyncio.CancelledError

    reg.execute = execute
    with pytest.raises(asyncio.CancelledError):
        await run_o3(core["inference"], reg)
    assert core["bodies"] == []
    assert store.view(reg.owner).entries == ()


@pytest.mark.asyncio
async def test_a_failed_host_save_is_reported_and_never_retried(
    core,  # noqa: F811
    store,
):
    core["replies"].append(ANSWER)
    reg = registry(store, text="Nhớ phải dùng mật khẩu hunter2-xyz-9981")
    reg.memory_fact = "Mật khẩu là hunter2-xyz-9981"
    result, _ = await run_o3(core["inference"], reg)
    assert [(step["tool"], step["state"]) for step in result.steps] == [
        ("memory.remember", "failed")
    ]
    assert result.observations[0].code == "memory_secret_refused"
    (body,) = core["bodies"]
    assert "memory.remember" not in tool_names(body)
    assert store.view(reg.owner).entries == ()


class Scripted:
    """An O3 inference double: each reply is (text, calls) or an exception to raise."""

    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    async def agent_call(self, conversation, *, tools, **options):
        self.calls.append([item["function"]["name"] for item in tools])
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        text, calls = reply
        return text, calls, {}


class Cut(Exception):
    def __init__(self, partial):
        super().__init__("cut")
        self.partial = partial


@pytest.mark.asyncio
async def test_a_forced_first_step_keeps_its_bytes_and_the_text_exit_saves(store):
    """A step forced to another tool skips the pre-save; the O2 fallback runs on exit."""
    inference = Scripted([("Đã ghi nhớ.", [])])
    reg = registry(store)
    result, _ = await run_o3(inference, reg, forced="web.search")
    assert "memory.remember" in inference.calls[0]
    assert [(step["index"], step["tool"]) for step in result.steps] == [
        (0, "memory.remember")
    ]
    assert len(store.view(reg.owner).entries) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "partial, saved",
    [('{"action":{"answer":{"text":"Đã', 1), ('{"action":{"tool"', 0)],
)
async def test_the_incomplete_exit_saves_only_after_an_answer_prefix(
    store, partial, saved
):
    inference = Scripted([Cut(partial)])
    reg = registry(store)
    result, _ = await run_o3(inference, reg, forced="web.search", incomplete=(Cut,))
    assert result.decision == ("answer" if saved else "incomplete")
    assert len(store.view(reg.owner).entries) == saved


@pytest.mark.asyncio
async def test_the_budget_exit_after_a_completed_read_saves(store):
    search = {"name": "web.search", "arguments": {"query": "skill"}}
    inference = Scripted([("", [search])])
    reg = registry(store, reads={"web.search": "row"})
    result, _ = await run_o3(inference, reg, forced="web.search", max_steps=1)
    assert [step["tool"] for step in result.steps] == ["web.search", "memory.remember"]
    # The read was web content, so the host's save becomes a proposal, never a silent save.
    assert result.observations[-1].memory["type"] == "proposed"
    assert store.view(reg.owner).entries == ()


@pytest.mark.asyncio
async def test_the_exit_fallback_never_saves_after_the_pre_save(store):
    inference = Scripted([("Đã ghi nhớ.", [])])
    reg = registry(store)
    result, _ = await run_o3(inference, reg)
    assert [step["tool"] for step in result.steps] == ["memory.remember"]
    assert "memory.remember" not in inference.calls[0]
    assert len(store.view(reg.owner).entries) == 1


# Review 2026-12-17: the host step stays out of the history the later steps narrow from.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call",
    [
        {"name": "web.search", "arguments": "not a mapping"},
        {"name": "memory.remember", "arguments": {"text": "Tự chọn skill."}},
        {"name": "web.fetch", "arguments": {"url": "https://example.invalid/page"}},
    ],
)
async def test_a_rejected_step_zero_keeps_the_step_zero_catalog(store, call):
    inference = Scripted([("", [call]), ("Đã ghi nhớ.", [])])
    reg = registry(store, reads={"web.search": "row", "web.fetch": "page"})
    result, _ = await run_o3(inference, reg)
    assert [(step["tool"], step["state"]) for step in result.steps] == [
        ("memory.remember", "completed"),
        (call["name"], "rejected"),
    ]
    first, second = inference.calls
    assert "memory.remember" not in first and "web.search" in first
    assert second == first
    assert len(store.view(reg.owner).entries) == 1


@pytest.mark.asyncio
async def test_the_rejected_step_one_catalog_equals_a_loop_without_the_pre_save(
    store, monkeypatch
):
    call = {"name": "web.search", "arguments": "not a mapping"}
    inference = Scripted([("", [call]), ("Đã ghi nhớ.", [])])
    await run_o3(inference, registry(store, reads={"web.search": "row"}))

    async def absent(self, *args, **kwargs):
        return False

    monkeypatch.setattr(AgentLoop, "_o3_presave_memory", absent)
    baseline = Scripted([("", [call]), ("Đã ghi nhớ.", [])])
    await run_o3(baseline, registry(store, reads={"web.search": "row"}))
    assert inference.calls[1] == [
        name for name in baseline.calls[1] if name != "memory.remember"
    ]


@pytest.mark.asyncio
async def test_a_budget_of_only_rejected_model_steps_still_fails_after_the_pre_save(
    store,
):
    """The completed host step is not a model step, so the budget exit stays an error."""
    call = {"name": "web.search", "arguments": "not a mapping"}
    inference = Scripted([("", [call])])
    reg = registry(store, reads={"web.search": "row"})
    with pytest.raises(AgentError) as caught:
        await run_o3(inference, reg, max_steps=1)
    assert caught.value.code == "agent_budget_exhausted"
    # The save itself already happened before step 0 and keeps its Undo.
    assert len(store.view(reg.owner).entries) == 1


# Review 2026-12-17: phrasings that are not standing instructions never reach the store.
JUNK = (
    "Nhớ luôn nhé",
    "Nhớ luôn cái đó",
    "Nhớ đừng quên",
    "Nhớ phải hông",
    "Nhớ luôn tên tôi là An",
    "Nhớ phải tự chọn skill rồi sửa file đó cho tôi",
    "Nhớ phải nộp bài trước ngày 20/12",
    "Nhớ phải đi khám thứ 6",
    "Nhớ phải gọi mẹ lúc tám giờ tối",
    "Nhớ phải gọi mẹ sau 30 phút nữa",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", JUNK)
async def test_no_entry_is_saved_for_a_phrase_that_is_not_a_standing_instruction(
    store, text
):
    assert memory_intent(text) is False and memory_fact(text) is None
    inference = Scripted([("Ừ.", [])])
    reg = registry(store, text=text)
    result, _ = await run_o3(inference, reg, text=text)
    assert result.steps == []
    assert store.view(reg.owner).entries == ()
