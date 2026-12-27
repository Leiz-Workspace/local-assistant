"""ADR-212 step 3: the O3 loop — native calls, parallel reads, pair-repeat guard, fallback."""

import asyncio
import json
import logging

import httpx
import pytest

import apps.harness.inference as inference_module
from apps.harness.inference import ProductInference
from src.application.services import context_composer
from src.application.services.agent_loop import (
    LINK_NUDGE,
    AgentError,
    AgentLoop,
    has_call_markup,
    strip_call_markup,
)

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
    """Step 1 runs the call; step 2 repeats it (rejected); step 3 repeats again: the caller
    answers from the one result (ADR-233)."""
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
    result = await o3_loop(core["inference"], registry).run(MESSAGES)
    assert (result.exit, result.answer) == ("repeat", "")
    assert len(core["executed"]) == 1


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


# --- ADR-222 §12.5: raw tool-call markup in the stop step -------------------------------------

XML_CALL = (
    "<tool_call>\n<function=file.search>\n<parameter=query>\nhạn\n</parameter>\n"
    "</function>\n</tool_call>"
)


@pytest.mark.asyncio
async def test_markup_only_stop_goes_to_answer_path(core, caplog):
    """A stop step that is only markup ends with no text, so the route answers itself."""
    caplog.set_level(logging.INFO)
    core["replies"].append(answer_reply(XML_CALL + "\n"))
    result = await o3_loop(core["inference"], Registry(core["executed"])).run(MESSAGES)
    assert result.answer == "" and result.final_text is False
    assert result.exit == "markup" and result.decision == "answer"
    assert core["executed"] == [] and len(core["bodies"]) == 1
    assert "agent_call_markup engine=o3 step=0 stripped=1" in caplog.text
    assert "agent_call_answer" not in caplog.text
    assert "hạn" not in caplog.text


@pytest.mark.asyncio
async def test_prose_then_markup_keeps_prose(core):
    core["replies"].append(answer_reply("Hạn là ngày 15.\n\n" + XML_CALL))
    result = await o3_loop(core["inference"], Registry(core["executed"])).run(MESSAGES)
    assert result.answer == "Hạn là ngày 15."
    assert result.final_text is True and result.exit == "final_text"


@pytest.mark.asyncio
async def test_unterminated_markup_stripped(core):
    text = (
        "Tôi sẽ sửa tệp.\n<tool_call>\n<function=code.run>\n<parameter=code>\nprint(1)"
    )
    core["replies"].append(answer_reply(text))
    result = await o3_loop(core["inference"], Registry(core["executed"])).run(MESSAGES)
    assert result.answer == "Tôi sẽ sửa tệp." and result.exit == "final_text"


@pytest.mark.asyncio
async def test_json_markup_stripped(core):
    text = '<tool_call>\n{"name": "file.search", "arguments": {"query": "hạn"}}\n</tool_call>'
    core["replies"].append(answer_reply(text))
    result = await o3_loop(core["inference"], Registry(core["executed"])).run(MESSAGES)
    assert result.answer == "" and result.exit == "markup"


@pytest.mark.asyncio
async def test_fenced_markup_untouched(core):
    text = "Ví dụ một lệnh gọi:\n```xml\n" + XML_CALL + "\n```\nHết."
    core["replies"].append(answer_reply(text))
    result = await o3_loop(core["inference"], Registry(core["executed"])).run(MESSAGES)
    assert result.answer == text and result.exit == "final_text"


@pytest.mark.asyncio
async def test_inline_mention_untouched(core, caplog):
    caplog.set_level(logging.INFO)
    text = "Mô hình dùng thẻ <tool_call> và </tool_call> để gọi công cụ."
    core["replies"].append(answer_reply(text))
    result = await o3_loop(core["inference"], Registry(core["executed"])).run(MESSAGES)
    assert result.answer == text and result.final_text is True
    assert "agent_call_markup" not in caplog.text


@pytest.mark.asyncio
async def test_normal_answer_bytes_unchanged(core):
    text = (
        "  Hạn là **30/6**.\n\n- a\n\n\n\n- b <function=x>\n```\n<tool_call>{\n```\n "
    )
    core["replies"].append(answer_reply(text))
    result = await o3_loop(core["inference"], Registry(core["executed"])).run(MESSAGES)
    assert result.answer == text and result.exit == "final_text"


def test_strip_call_markup_cases():
    assert strip_call_markup("A\n<function=web.search>\n<parameter=q>\nx\n") == "A"
    assert (
        strip_call_markup("A\n\n" + XML_CALL + "\n\n\nB\n</function>\n" + XML_CALL)
        == "A\n\nB"
    )
    assert (
        strip_call_markup('Xem <tool_call>{"name":"x"}</tool_call> nhé') == "Xem  nhé"
    )
    assert not has_call_markup("A\n</tool_call>\nB")
    assert has_call_markup("<function=a.b>\n<parameter=x>\n1\n</parameter>")


class O3Script:
    """A scripted O3 model: each step returns (text, calls)."""

    def __init__(self, steps):
        self.steps = list(steps)

    async def agent_call(self, conversation, *, tools, thinking, **options):
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        text, calls = step
        return text, calls, {}


class O2Script:
    def __init__(self, actions):
        self.actions = list(actions)

    async def action(self, messages, *, catalog=(), **options):
        return json.dumps(self.actions.pop(0), ensure_ascii=False)


class Repeatable(Registry):
    repeatable_tools = frozenset({"file.search"})


class Cut(Exception):
    partial = '{"action": {"answer": {"text": "Hạn'


def search(query="hạn"):
    return [{"name": "file.search", "arguments": {"query": query}}]


def o2_call(query="hạn"):
    return {"action": {"call": {"tool": "file.search", "args": {"query": query}}}}


@pytest.mark.asyncio
async def test_exit_tag_per_exit():
    """Every O3 and O2 exit names itself; the O2 answer keeps the default tag."""
    run = [{"role": "user", "content": "Tìm hạn"}]

    async def o3(steps, registry=None, **options):
        loop = AgentLoop(
            O3Script(steps),
            registry or Registry([]),
            mode="auto",
            engine="o3",
            decision_only=True,
            **options,
        )
        return await loop.run(run)

    assert (await o3([("Hạn là 15.", [])])).exit == "final_text"
    assert (await o3([(XML_CALL, [])])).exit == "markup"
    assert (await o3([("", search())], max_steps=1)).exit == "budget"
    repeat = await o3([("", search()), ("", search()), ("", search())], Repeatable([]))
    assert repeat.exit == "repeat" and repeat.answer == ""
    for partial in ('{"action": {"answer": {"text": "Hạn', "<tool_call>"):
        Cut.partial = partial
        cut = await o3([Cut()], incomplete=(Cut,))
        assert cut.exit == "incomplete" and cut.final_text is False

    async def o2(actions, registry=None, **options):
        loop = AgentLoop(
            O2Script(actions),
            registry or Registry([]),
            mode="auto",
            decision_only=True,
            **options,
        )
        return await loop.run(run)

    answered = await o2([{"action": {"answer": {"text": "Hạn là 15."}}}])
    assert answered.exit == "answer"
    assert (await o2([o2_call()], max_steps=1)).exit == "budget"
    repeated = await o2([o2_call(), o2_call(), o2_call()], Repeatable([]))
    assert repeated.exit == "repeat"


# --- route: flag off, the markup never reaches the client -------------------------------------


@pytest.mark.parametrize("path", ["/chat/stream", "/chat"])
def test_flag_off_markup_never_streamed(auth_settings, tmp_path, monkeypatch, path):
    from apps.harness.assistant_flags import AGENT_FILE_CODE_ENV
    from tests.test_agent_create_tools import agent_client
    from tests.test_harness_chat_stream import frames
    from tests.test_product_harness import PREFIX, bearer

    monkeypatch.delenv(AGENT_FILE_CODE_ENV, raising=False)
    monkeypatch.setenv("ASSISTANT_AGENT_ENGINE", "o3")
    client, inference = agent_client(tmp_path, monkeypatch, [], image=False)
    agent_calls = []

    async def agent_call(conversation, *, tools, thinking, **options):
        agent_calls.append(len(tools))
        return XML_CALL, [], {}

    inference.agent_call = agent_call
    with client:
        response = client.post(
            PREFIX + path,
            headers=bearer(auth_settings),
            json={"messages": [{"role": "user", "content": "Tạo file Word báo cáo"}]},
        )
    assert response.status_code == 200, response.text
    assert agent_calls == [agent_calls[0]]
    # The answer comes from the measured answer path, not from the loop's markup.
    assert len(inference.calls) == 1
    assert "<tool_call>" not in response.text and "<function=" not in response.text
    if path == "/chat":
        content = response.json()["result"]["choices"][0]["message"]["content"]
        assert content == "fixture answer"
    else:
        deltas = [
            choice.get("delta", {}).get("content") or ""
            for event, data in frames(response.text)
            if event == "message" and data not in (None, "[DONE]")
            for choice in json.loads(data).get("choices", [])
        ]
        assert "".join(deltas) == "fixture"


def test_code_failed_not_counted_as_infra_failure():
    """A program that ran and raised is a run, not an infrastructure failure (keep_repeatable)."""
    from src.application.services.agent_loop import keep_repeatable

    catalog = [{"name": "code.run", "effect": "C"}]
    raised = {
        "tool": "code.run",
        "args": {"code": "x"},
        "state": "completed",
        "code_failed": True,
    }
    infra = {"tool": "code.run", "args": {"code": "y"}, "state": "failed"}
    repeatable = frozenset({"code.run"})
    assert keep_repeatable(catalog, (), [raised] * 5, repeatable) == tuple(catalog)
    assert keep_repeatable(catalog, (), [infra], repeatable) == tuple(catalog)
    assert keep_repeatable(catalog, (), [infra, infra], repeatable) == ()


# --- a typed link the model did not open (ADR-067) ------------------------------------------

PDF = "https://example.org/bao-cao.pdf"
ASK_PDF = [
    {"role": "user", "content": f"Đọc tệp {PDF} và cho biết nhiệt độ tăng bao nhiêu"}
]


def fetch_reply(url=PDF):
    call = tool_call(1, name="web.fetch")
    call["function"]["arguments"] = json.dumps({"url": url})
    return {
        "finish_reason": "tool_calls",
        "message": {"content": "", "tool_calls": [call]},
    }


@pytest.mark.asyncio
async def test_an_answer_that_skipped_the_typed_link_is_reminded_once(core):
    core["replies"] += [
        answer_reply("Tôi không đọc được PDF, nhưng tôi nhớ là 9 độ."),
        fetch_reply(),
        answer_reply("Tăng 1,1 độ, ở trang 5."),
    ]
    registry = Registry(core["executed"], names=("web.fetch",))
    result = await o3_loop(core["inference"], registry).run(ASK_PDF)
    assert result.answer == "Tăng 1,1 độ, ở trang 5."
    assert core["executed"] == [("web.fetch", {"url": PDF})]
    said = [str(item["content"]) for item in core["bodies"][1]["messages"]]
    assert LINK_NUDGE.format(urls=PDF) in said[-1]
    # The invented draft is gone once the page was read.
    assert "9 độ" not in json.dumps(core["bodies"][2], ensure_ascii=False)


@pytest.mark.asyncio
async def test_a_second_answer_without_the_link_stands(core):
    core["replies"] += [answer_reply("Thư của bạn đây."), answer_reply("Thư đây.")]
    registry = Registry(core["executed"], names=("web.fetch",))
    result = await o3_loop(core["inference"], registry).run(ASK_PDF)
    assert result.answer == "Thư đây." and core["executed"] == []
    assert len(core["bodies"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ask", "names"),
    [
        ("Nhiệt độ trái đất tăng bao nhiêu", ("web.fetch",)),
        ("So sánh Node.js và report.md", ("web.fetch",)),
        (f"Đọc {PDF}", ("file.search",)),
    ],
    ids=["no-link", "file-names", "tool-not-offered"],
)
async def test_no_link_reminder_when_it_is_not_due(core, ask, names):
    core["replies"].append(answer_reply("Trả lời."))
    registry = Registry(core["executed"], names=names)
    result = await o3_loop(core["inference"], registry).run(
        [{"role": "user", "content": ask}]
    )
    assert result.answer == "Trả lời." and len(core["bodies"]) == 1
