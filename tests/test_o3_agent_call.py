"""ADR-212 step 2: ProductInference.agent_call at the harness_agent seal site (offline)."""

import json

import httpx
import pytest

import apps.harness.inference as inference_module
from apps.harness.inference import IncompleteCompletion, ProductInference
from src.application.services import context_composer
from src.infrastructure.inference.core_request_seal import CoreRequestRejected

MESSAGES = [{"role": "user", "content": "Tìm hạn hợp đồng trong tệp"}]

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
    """Gateway stand-in: no model check, four UTF-8 bytes per token."""

    def __init__(self, *args, **kwargs):
        self.base_url, self.model_id = "http://core", "m"

    def _timeout(self):
        return 5

    async def _verify_model(self, client):
        return None

    async def _count_input_tokens(self, client, messages, thinking=False):
        return sum(len(str(item.get("content", "")).encode()) for item in messages) // 4


@pytest.fixture
def core(monkeypatch):
    """Real agent_call against a scripted CORE; records every request body."""
    monkeypatch.setattr(inference_module, "LlamaGateway", Gateway)
    monkeypatch.setattr(
        inference_module,
        "get_model_profile",
        lambda _: {"base_url": "http://core", "model_id": "m"},
    )
    monkeypatch.setattr(inference_module, "active_profile", lambda: "core")
    monkeypatch.setattr(inference_module, "require_current_binding", lambda: None)
    monkeypatch.setattr(context_composer, "require_current_binding", lambda: None)
    state = {"replies": [], "bodies": []}

    def reply(content=None, finish="stop", tool_calls=None):
        message = {"content": content}
        if tool_calls is not None:
            message["tool_calls"] = tool_calls
        state["replies"].append({"finish_reason": finish, "message": message})

    async def handler(request):
        if not request.url.path.endswith("/chat/completions"):
            return httpx.Response(404)
        state["bodies"].append(json.loads(request.content))
        item = state["replies"].pop(0)
        return httpx.Response(200, json={"choices": [item]})

    state["inference"] = ProductInference(transport=httpx.MockTransport(handler))
    state["reply"] = reply
    return state


@pytest.mark.asyncio
async def test_call_step_sends_tools_and_parses_native_tool_calls(core):
    core["reply"](
        content="",
        tool_calls=[
            {
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "file.search",
                    "arguments": json.dumps({"query": "hạn"}),
                },
            }
        ],
    )
    text, calls, report = await core["inference"].agent_call(
        MESSAGES, tools=TOOLS, thinking=False
    )
    assert text == ""
    assert calls == [{"name": "file.search", "arguments": {"query": "hạn"}}]
    body = core["bodies"][0]
    # The native tool fields went out through the agent seal.
    assert body["tool_choice"] == "auto"
    assert body["tools"][0]["function"]["name"] == "file.search"
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert report["preset_selected"] == "fast"


@pytest.mark.asyncio
async def test_stop_step_takes_the_unlimited_plan_and_returns_the_answer_text(core):
    core["reply"](content="Hạn chót là ngày 15 tháng 12.")
    text, calls, report = await core["inference"].agent_call(
        MESSAGES, tools=TOOLS, thinking=True
    )
    assert text == "Hạn chót là ngày 15 tháng 12."
    assert calls == []
    body = core["bodies"][0]
    assert "tools" in body and body["tool_choice"] == "auto"
    # A stop step keeps the user's own thinking plan (unlimited: thinking on, no cap).
    assert body["chat_template_kwargs"] == {"enable_thinking": True}


@pytest.mark.asyncio
async def test_both_text_and_calls_in_one_reply_are_returned_together(core):
    core["reply"](
        content="Đang tra tệp.",
        tool_calls=[
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "file.search", "arguments": '{"query": "hạn"}'},
            }
        ],
    )
    text, calls, _report = await core["inference"].agent_call(
        MESSAGES, tools=TOOLS, thinking=False
    )
    assert text == "Đang tra tệp."
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_non_json_arguments_come_back_none_for_the_loop_to_reject(core):
    core["reply"](
        tool_calls=[
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "file.search", "arguments": "not json"},
            }
        ]
    )
    _text, calls, _report = await core["inference"].agent_call(
        MESSAGES, tools=TOOLS, thinking=False
    )
    assert calls == [{"name": "file.search", "arguments": None}]


@pytest.mark.asyncio
async def test_a_cut_reply_raises_incomplete_completion_with_partial(core):
    core["reply"](content="Trả lời bị cắt giữa", finish="length")
    with pytest.raises(IncompleteCompletion) as error:
        await core["inference"].agent_call(MESSAGES, tools=TOOLS, thinking=True)
    assert error.value.capped is True
    assert error.value.partial == "Trả lời bị cắt giữa"


@pytest.mark.asyncio
async def test_a_tool_calls_finish_with_calls_is_a_completed_step(core):
    # Live llama.cpp ends a call step with finish_reason "tool_calls" and the calls in
    # the message (TPE-2-O3 2026-12-15: UNVERIFIED without this branch, 316/400 dead).
    core["reply"](
        finish="tool_calls",
        tool_calls=[
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "file.search", "arguments": '{"query": "hạn"}'},
            }
        ],
    )
    text, calls, _report = await core["inference"].agent_call(
        MESSAGES, tools=TOOLS, thinking=False
    )
    assert text == ""
    assert calls == [{"name": "file.search", "arguments": {"query": "hạn"}}]


@pytest.mark.asyncio
async def test_an_unverified_status_raises_incomplete_without_partial(core):
    # UNVERIFIED without tool calls stays a finite failure: an exotic finish reason
    # (or a tool_calls finish whose message carries no calls) is not a step.
    core["reply"](finish="tool_calls")
    with pytest.raises(IncompleteCompletion) as error:
        await core["inference"].agent_call(MESSAGES, tools=TOOLS, thinking=False)
    assert error.value.partial is None


@pytest.mark.asyncio
async def test_a_tool_result_message_reaches_the_seal_with_its_call_id(core):
    core["reply"](content="ok")
    messages = [
        *MESSAGES,
        dict(
            role="assistant",
            content="",
            tool_calls=[
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "file.search", "arguments": "{}"},
                }
            ],
        ),
        dict(
            role="tool",
            content="<tool_result>\nrow\n</tool_result>",
            tool_call_id="call_1",
        ),
    ]
    _text, _calls, _report = await core["inference"].agent_call(
        messages, tools=TOOLS, thinking=False
    )
    sent = core["bodies"][0]["messages"]
    assert sent[-1]["role"] == "tool"
    assert sent[-1]["tool_call_id"] == "call_1"


@pytest.mark.asyncio
async def test_a_model_invented_tool_call_id_is_refused_before_any_http_call(core):
    core["reply"](content="ok")
    messages = [
        *MESSAGES,
        dict(
            role="assistant",
            content="",
            tool_calls=[
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "file.search", "arguments": "{}"},
                }
            ],
        ),
        dict(role="tool", content="x", tool_call_id="model-invented"),
    ]
    with pytest.raises(CoreRequestRejected) as error:
        await core["inference"].agent_call(messages, tools=TOOLS, thinking=False)
    # The seal rejected the shape before any request left the process.
    assert error.value.reason == "tool_message"
    assert core["bodies"] == []
