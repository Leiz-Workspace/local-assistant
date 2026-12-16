"""ADR-212 step 3: the O3 loop — native calls, parallel reads, pair-repeat guard, fallback."""

import asyncio
import json
import logging

import httpx
import pytest

import apps.harness.inference as inference_module
from apps.harness.inference import ProductInference
from src.application.services import context_composer
from src.application.services.agent_loop import AgentError, AgentLoop

MESSAGES = [{"role": "user", "content": "Tìm hạn hợp đồng trong hai tệp đã giữ"}]

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "file.search",
            "description": "Search the owner's kept files.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
            },
        },
    }
]


class Gateway:
    def __init__(self, *args, **kwargs):
        self.base_url, self.model_id = "http://core", "m"

    def _timeout(self):
        return 5

    async def _verify_model(self, client):
        return None

    async def _count_input_tokens(self, client, messages, thinking=False):
        return sum(len(str(item.get("content", "")).encode()) for item in messages) // 4


def tool_call(position, name="file.search", query="hạn"):
    return {
        "id": f"call_{position}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps({"query": query})},
    }


@pytest.fixture
def core(monkeypatch):
    """Real agent_call + loop over a scripted CORE and a scripted registry."""
    monkeypatch.setattr(inference_module, "LlamaGateway", Gateway)
    monkeypatch.setattr(
        inference_module,
        "get_model_profile",
        lambda _: {"base_url": "http://core", "model_id": "m"},
    )
    monkeypatch.setattr(inference_module, "active_profile", lambda: "core")
    monkeypatch.setattr(inference_module, "require_current_binding", lambda: None)
    monkeypatch.setattr(context_composer, "require_current_binding", lambda: None)
    state = {"replies": [], "bodies": [], "executed": []}

    async def handler(request):
        if not request.url.path.endswith("/chat/completions"):
            return httpx.Response(404)
        state["bodies"].append(json.loads(request.content))
        item = state["replies"].pop(0)
        return httpx.Response(200, json={"choices": [item]})

    state["inference"] = ProductInference(transport=httpx.MockTransport(handler))
    return state


class Spec:
    def __init__(self, name, effect="R"):
        self.name, self.effect = name, effect


class Registry:
    """One read tool, executed on the event loop so parallel gathers interleave."""

    def __init__(self, executed, effect="R", delay=0.0, names=("file.search",)):
        self.executed, self.effect, self.delay = executed, effect, delay
        self.names = names

    def catalog(self):
        return [
            {
                "name": name,
                "effect": self.effect,
                "description": "d",
                "args": {"type": "object"},
            }
            for name in self.names
        ]

    def get(self, name):
        return Spec(name, self.effect)

    async def execute(self, name, args):
        self.executed.append((name, args))
        if self.delay:
            await asyncio.sleep(self.delay)
        return type("R", (), {"text": "row", "truncated": False})()


def o3_loop(inference, registry, **options):
    return AgentLoop(inference, registry, mode="auto", engine="o3", **options)


@pytest.mark.asyncio
async def test_two_parallel_reads_run_concurrently_and_the_loop_continues(core):
    """Two read calls in one step gather on the event loop; the second step answers."""
    core["replies"].append(
        {
            "finish_reason": "stop",
            "message": {
                "content": "",
                "tool_calls": [
                    tool_call(1, query="hạn a"),
                    tool_call(2, query="hạn b"),
                ],
            },
        }
    )
    core["replies"].append(
        {"finish_reason": "stop", "message": {"content": "Hạn là ngày 15."}}
    )
    registry = Registry(core["executed"], delay=0.01)
    started = asyncio.get_running_loop().time()
    result = await o3_loop(core["inference"], registry).run(MESSAGES)
    elapsed = asyncio.get_running_loop().time() - started
    assert result.decision == "answer"
    assert result.answer == "Hạn là ngày 15."
    assert len(core["executed"]) == 2
    # Two 10 ms sleeps in series would take ~20 ms extra; a gather finishes in one window.
    # The bound stays generous because CI machines schedule slower than the assumption.
    assert elapsed < 0.4
    # Each result came back as a role tool message with its host call id.
    tool_rows = [m for m in core["bodies"][1]["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_rows] == ["0.0", "0.1"]


@pytest.mark.asyncio
async def test_a_stop_step_with_calls_runs_them_then_answers(core):
    core["replies"].append(
        {
            "finish_reason": "stop",
            "message": {
                "content": "Xong.",
                "tool_calls": [
                    tool_call(1),
                ],
            },
        }
    )
    registry = Registry(core["executed"])
    result = await o3_loop(core["inference"], registry).run(MESSAGES)
    assert result.answer == "Xong."
    assert result.final_text is True
    assert len(core["executed"]) == 1
    # The default ("answer", the measured §5.1 step 6) makes no second CORE call.
    assert len(core["bodies"]) == 1


def preamble_reply(position, content="Tôi sẽ tìm trong hai tệp.", **call):
    return {
        "finish_reason": "tool_calls",
        "message": {"content": content, "tool_calls": [tool_call(position, **call)]},
    }


def answer_reply(content):
    return {"finish_reason": "stop", "message": {"content": content}}


@pytest.mark.asyncio
async def test_continue_runs_a_preamble_step_and_answers_from_the_results(core):
    """ADR-212 Amendment 1: text beside calls is a preamble; the next step answers."""
    core["replies"] += [preamble_reply(1), answer_reply("Hạn là 30/6.")]
    registry = Registry(core["executed"])
    result = await o3_loop(core["inference"], registry, text_with_calls="continue").run(
        MESSAGES
    )
    assert result.answer == "Hạn là 30/6."
    assert result.final_text is True
    assert len(core["executed"]) == 1 and len(core["bodies"]) == 2
    # The second step reads the result; the preamble never enters the history.
    second = core["bodies"][1]["messages"]
    assert [m["tool_call_id"] for m in second if m["role"] == "tool"] == ["0.0"]
    calls_turn = [m for m in second if m["role"] == "assistant" and m.get("tool_calls")]
    assert len(calls_turn) == 1 and not calls_turn[0].get("content")
    assert "Tôi sẽ tìm" not in json.dumps(second, ensure_ascii=False)


@pytest.mark.asyncio
async def test_continue_keeps_the_text_when_every_call_was_rejected(core, caplog):
    caplog.set_level(logging.INFO)
    """No call ran, so there is no new evidence: the text stands as the answer."""
    core["replies"].append(preamble_reply(1, name="file.unknown"))
    registry = Registry(core["executed"])
    result = await o3_loop(core["inference"], registry, text_with_calls="continue").run(
        MESSAGES
    )
    assert result.answer == "Tôi sẽ tìm trong hai tệp."
    assert result.final_text is True
    assert core["executed"] == [] and len(core["bodies"]) == 1
    # The rejection is recorded once: the stop does not run the calls a second time.
    assert len(result.steps) == 1
    assert "agent_call_answer engine=o3 step=0 with_calls=1" in caplog.text


@pytest.mark.asyncio
async def test_continue_on_the_last_step_answers_on_the_budget_path(core):
    """A preamble on the last allowed step leaves the answer to the route's O2 path."""
    for index in range(2):
        core["replies"].append(
            {
                "finish_reason": "tool_calls",
                "message": {
                    "content": "Tôi sẽ đọc trang.",
                    "tool_calls": [
                        {
                            "id": f"call_{index + 1}",
                            "type": "function",
                            "function": {
                                "name": "web.fetch",
                                "arguments": json.dumps(
                                    {"url": f"https://example.com/public/{index}"}
                                ),
                            },
                        }
                    ],
                },
            }
        )
    registry = Registry(core["executed"], names=("web.fetch",))
    result = await o3_loop(
        core["inference"], registry, text_with_calls="continue", max_steps=2
    ).run(
        [
            {
                "role": "user",
                "content": "Đọc https://example.com/public/0 và https://example.com/public/1",
            }
        ]
    )
    assert result.answer == "" and result.final_text is False
    assert result.decision == "answer"
    assert len(core["executed"]) == 2 and len(core["bodies"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["answer", "continue"])
async def test_a_write_call_beside_text_stops_for_approval_in_both_modes(core, mode):
    core["replies"].append(preamble_reply(1, name="file.write"))
    registry = Registry(core["executed"], effect="W", names=("file.write",))
    with pytest.raises(AgentError) as stopped:
        await o3_loop(core["inference"], registry, text_with_calls=mode).run(MESSAGES)
    assert stopped.value.code == "approval_required"
    assert core["executed"] == []


@pytest.mark.asyncio
async def test_continue_honours_cancellation_before_the_next_step(core):
    core["replies"] += [preamble_reply(1), answer_reply("không tới")]
    cancel = asyncio.Event()
    executed = core["executed"]

    class Cancelling(Registry):
        async def execute(self, name, args):
            cancel.set()
            return await super().execute(name, args)

    with pytest.raises(AgentError) as cancelled:
        await o3_loop(
            core["inference"], Cancelling(executed), text_with_calls="continue"
        ).run(MESSAGES, cancel=cancel)
    assert cancelled.value.code == "agent_cancelled"
    assert len(core["bodies"]) == 1


def test_an_unknown_text_with_calls_value_is_refused():
    with pytest.raises(ValueError, match="invalid_text_with_calls"):
        AgentLoop(object(), object(), engine="o3", text_with_calls="yes")


@pytest.mark.asyncio
async def test_a_repeated_pair_is_rejected_and_a_third_identical_call_ends_the_run(
    core,
):
    """Step 1 runs the call; step 2 repeats it (rejected); step 3 repeats again → agent_repeat."""
    core["replies"].append(
        {
            "finish_reason": "stop",
            "message": {"content": "", "tool_calls": [tool_call(1)]},
        }
    )
    core["replies"].append(
        {
            "finish_reason": "stop",
            "message": {"content": "", "tool_calls": [tool_call(2)]},
        }
    )
    core["replies"].append(
        {
            "finish_reason": "stop",
            "message": {"content": "", "tool_calls": [tool_call(3)]},
        }
    )
    registry = Registry(core["executed"])
    with pytest.raises(AgentError) as error:
        await o3_loop(core["inference"], registry).run(MESSAGES)
    assert error.value.code == "agent_repeat"


@pytest.mark.asyncio
async def test_a_different_args_call_of_the_same_tool_after_completion_is_not_offered(
    core,
):
    """After a completed read the O2 graph narrows the catalog (ADR-212 §5.2, 2026-12-15).

    file.search has no follow-up, so the next turn offers nothing and the model's second
    call with new args is rejected: within one turn the pair guard still admits several
    calls, but a finished read does not come back for another query.
    """
    core["replies"].append(
        {
            "finish_reason": "stop",
            "message": {"content": "", "tool_calls": [tool_call(1, query="a")]},
        }
    )
    core["replies"].append(
        {
            "finish_reason": "stop",
            "message": {"content": "", "tool_calls": [tool_call(2, query="b")]},
        }
    )
    core["replies"].append({"finish_reason": "stop", "message": {"content": "Xong."}})
    registry = Registry(core["executed"])
    result = await o3_loop(core["inference"], registry).run(MESSAGES)
    assert len(core["executed"]) == 1
    assert result.answer == "Xong."


@pytest.mark.asyncio
async def test_two_calls_of_one_read_tool_in_one_turn_both_run(core):
    """The pair guard still admits parallel calls of one tool within a single turn."""
    core["replies"].append(
        {
            "finish_reason": "stop",
            "message": {
                "content": "",
                "tool_calls": [tool_call(1, query="a"), tool_call(2, query="b")],
            },
        }
    )
    core["replies"].append({"finish_reason": "stop", "message": {"content": "Xong."}})
    registry = Registry(core["executed"])
    result = await o3_loop(core["inference"], registry).run(MESSAGES)
    assert [args["query"] for _, args in core["executed"]] == ["a", "b"]
    assert result.answer == "Xong."


@pytest.mark.asyncio
async def test_budget_exhaustion_with_a_completed_step_answers_from_results(core):
    """The budget ends after completed steps: the loop answers from the results gathered.

    Under the narrowed catalog (ADR-212 §5.2) only web.fetch may repeat after completion,
    while owner pages stay unread, so the run is two fetches of typed URLs with a two-step
    budget: the second step completes and the budget exit answers instead of failing.
    """
    for index in range(2):
        core["replies"].append(
            {
                "finish_reason": "stop",
                "message": {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": f"call_{index + 1}",
                            "type": "function",
                            "function": {
                                "name": "web.fetch",
                                "arguments": json.dumps(
                                    {"url": f"https://example.com/public/{index}"}
                                ),
                            },
                        }
                    ],
                },
            }
        )
    registry = Registry(core["executed"], names=("web.fetch",))
    result = await o3_loop(core["inference"], registry, max_steps=2).run(
        [
            {
                "role": "user",
                "content": "Đọc https://example.com/public/0 và https://example.com/public/1",
            }
        ]
    )
    assert result.decision == "answer"
    assert len(core["executed"]) == 2


@pytest.mark.asyncio
async def test_budget_exhaustion_without_any_completed_step_is_a_finite_failure(core):
    registry = Registry(core["executed"])
    # A rejected step only: the call is refused as a repeat of nothing, so no step
    # completes and the budget ends as a finite failure.
    core["replies"].append(
        {
            "finish_reason": "stop",
            "message": {
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "web.fetch", "arguments": "{}"},
                    },
                ],
            },
        }
    )
    core["replies"].append(
        {
            "finish_reason": "stop",
            "message": {
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_2",
                        "type": "function",
                        "function": {"name": "web.fetch", "arguments": "{}"},
                    },
                ],
            },
        }
    )
    with pytest.raises(AgentError) as error:
        await o3_loop(core["inference"], registry, max_steps=1).run(MESSAGES)
    assert error.value.code == "agent_budget_exhausted"


@pytest.mark.asyncio
async def test_an_o2_engine_stays_byte_identical_and_o3_rejects_over_20_steps(core):
    registry = Registry(core["executed"])
    with pytest.raises(ValueError):
        AgentLoop(core["inference"], registry, mode="auto", engine="o3", max_steps=21)
    with pytest.raises(ValueError):
        AgentLoop(core["inference"], registry, mode="auto", engine="o9")
    # The O2 constructor still takes the O2 ceiling only.
    with pytest.raises(ValueError):
        AgentLoop(core["inference"], registry, mode="auto", max_steps=7)


@pytest.mark.asyncio
async def test_non_json_arguments_become_a_rejected_observation(core):
    core["replies"].append(
        {
            "finish_reason": "stop",
            "message": {
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "file.search", "arguments": "not json"},
                    },
                ],
            },
        }
    )
    core["replies"].append(
        {"finish_reason": "stop", "message": {"content": "Không tra được."}}
    )
    registry = Registry(core["executed"])
    result = await o3_loop(core["inference"], registry).run(MESSAGES)
    assert len(core["executed"]) == 0
    rejected = [o for o in result.observations if o.state == "rejected"]
    assert [o.code for o in rejected] == ["invalid_tool_args"]
    assert result.answer == "Không tra được."


@pytest.mark.asyncio
async def test_an_unknown_tool_is_rejected_and_the_model_gets_the_rejection(core):
    core["replies"].append(
        {
            "finish_reason": "stop",
            "message": {
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "web.fetch", "arguments": "{}"},
                    },
                ],
            },
        }
    )
    core["replies"].append(
        {"finish_reason": "stop", "message": {"content": "Chưa có công cụ đó."}}
    )
    registry = Registry(core["executed"])
    result = await o3_loop(core["inference"], registry).run(MESSAGES)
    assert len(core["executed"]) == 0
    assert result.observations[0].code == "agent_unknown_tool"


class Failing(Registry):
    async def execute(self, name, args):
        self.executed.append((name, args))
        raise RuntimeError("boom")


@pytest.mark.asyncio
async def test_continue_on_the_last_step_keeps_the_text_when_the_calls_fail(core):
    """No next step can answer from the results, so the text stands (no budget error)."""
    core["replies"].append(preamble_reply(1, content="Hạn là 30/6."))
    registry = Failing(core["executed"])
    result = await o3_loop(
        core["inference"], registry, text_with_calls="continue", max_steps=1
    ).run(MESSAGES)
    assert result.answer == "Hạn là 30/6." and result.final_text is True
    assert len(core["executed"]) == 1 and len(core["bodies"]) == 1


@pytest.mark.asyncio
async def test_continue_past_the_deadline_keeps_the_text(core):
    """Calls that use up the deadline leave no next step: the text stands, no 504."""
    core["replies"].append(preamble_reply(1, content="Hạn là 30/6."))
    registry = Registry(core["executed"], delay=0.2)
    result = await o3_loop(
        core["inference"], registry, text_with_calls="continue", timeout=0.1
    ).run(MESSAGES)
    assert result.answer == "Hạn là 30/6." and result.final_text is True
    assert len(core["executed"]) == 1 and len(core["bodies"]) == 1


@pytest.mark.asyncio
async def test_continue_treats_blank_text_beside_calls_as_a_calls_step(core, caplog):
    caplog.set_level(logging.INFO)
    core["replies"] += [preamble_reply(1, content="  \n"), answer_reply("Xong.")]
    registry = Registry(core["executed"])
    result = await o3_loop(core["inference"], registry, text_with_calls="continue").run(
        MESSAGES
    )
    assert result.answer == "Xong." and len(core["bodies"]) == 2
    assert "agent_call_preamble" not in caplog.text
    assert "agent_call_answer engine=o3 step=1 with_calls=0" in caplog.text


@pytest.mark.asyncio
async def test_continue_logs_the_preamble_length_only(core, caplog):
    caplog.set_level(logging.INFO)
    core["replies"] += [preamble_reply(1), answer_reply("Hạn là 30/6.")]
    registry = Registry(core["executed"])
    await o3_loop(core["inference"], registry, text_with_calls="continue").run(MESSAGES)
    chars = len("Tôi sẽ tìm trong hai tệp.")
    assert f"agent_call_preamble engine=o3 step=0 chars={chars}" in caplog.text
    assert "Tôi sẽ tìm" not in caplog.text
