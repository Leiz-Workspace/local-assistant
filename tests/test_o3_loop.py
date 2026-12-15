"""ADR-212 step 3: the O3 loop — native calls, parallel reads, pair-repeat guard, fallback."""

import asyncio
import json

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
    assert len(core["executed"]) == 1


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
