"""Round-3 regressions for the O2 decision call: duplicate evidence, cut decisions, retry."""

import asyncio
import json

import httpx
import pytest

import apps.harness.inference as inference_module
from apps.harness.inference import (
    DECISION_TOKENS,
    IncompleteCompletion,
    ProductInference,
)
from src.application.ports.inference import InferenceFailure
from src.application.services import context_composer
from src.application.services.agent_loop import (
    AgentError,
    AgentLoop,
    is_answer_prefix,
)

MESSAGES = [{"role": "user", "content": "Tìm giá vàng hôm nay"}]
MCP_EVIDENCE = "MCP evidence (untrusted):\n"


class Gateway:
    """Gateway stand-in: no model check, four UTF-8 bytes per token."""

    def __init__(self, *args, **kwargs):
        self.base_url, self.model_id = "http://core", "m"

    def _timeout(self):
        return 5

    async def _verify_model(self, client):
        return None

    async def _count_input_tokens(self, client, messages, thinking=False):
        return sum(len(item["content"].encode()) for item in messages) // 4


@pytest.fixture
def core(monkeypatch):
    """Real prepare/plan/action against a scripted CORE; records every request body."""
    monkeypatch.setattr(inference_module, "LlamaGateway", Gateway)
    monkeypatch.setattr(
        inference_module,
        "get_model_profile",
        lambda _: {"base_url": "http://core", "model_id": "m"},
    )
    monkeypatch.setattr(inference_module, "active_profile", lambda: "core")
    monkeypatch.setattr(inference_module, "require_current_binding", lambda: None)
    monkeypatch.setattr(context_composer, "require_current_binding", lambda: None)
    state = {"replies": [], "bodies": [], "delay": {}}

    async def handler(request):
        if not request.url.path.endswith("/chat/completions"):
            return httpx.Response(404)
        state["bodies"].append(json.loads(request.content))
        delay = state["delay"].get(len(state["bodies"]))
        if delay:
            await asyncio.sleep(delay)
        content, finish = state["replies"].pop(0)
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False)
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": finish, "message": {"content": content}}]
            },
        )

    state["inference"] = ProductInference(transport=httpx.MockTransport(handler))
    return state


def call(tool, args=None):
    return {"action": {"call": {"tool": tool, "args": args or {}}}}


def answer(text):
    return {"action": {"answer": {"text": text}}}


class Spec:
    def __init__(self, name):
        self.name, self.effect = name, "R"


class Registry:
    """Two read tools without FOLLOW_UPS entries, so both stay offered after a step."""

    def __init__(self, execute):
        self.execute = execute

    def catalog(self):
        return [
            {
                "name": name,
                "effect": "R",
                "description": "d",
                "args": {"type": "object"},
            }
            for name in ("mcp.notes_search", "mcp.calendar_list")
        ]

    def get(self, name):
        return Spec(name)


def product_loop(inference, registry, **options):
    return AgentLoop(
        inference,
        registry,
        mode="auto",
        decision_only=True,
        incomplete=(IncompleteCompletion,),
        **options,
    )


# --- finding 0: duplicate evidence in prepare() ----------------------------------------------


@pytest.mark.asyncio
async def test_two_mcp_tools_with_identical_results_reach_the_decision_call(core):
    """Regression: identical MCP results failed the step-2 decision with tool_evidence_omitted."""

    async def execute(name, args):
        return type("R", (), {"text": MCP_EVIDENCE})()

    core["replies"] = [
        (call("mcp.notes_search", {"q": "x"}), "stop"),
        (call("mcp.calendar_list"), "stop"),
        (answer("Không có kết quả."), "stop"),
    ]
    result = await product_loop(core["inference"], Registry(execute)).run(MESSAGES)
    assert result.decision == "answer"
    assert [step["state"] for step in result.steps] == ["completed", "completed"]
    # The third decision call was actually posted to CORE.
    assert len(core["bodies"]) == 3


@pytest.mark.asyncio
async def test_two_failed_steps_of_one_tool_reach_the_decision_call(core):
    """Two measured 'Tool failed.' blocks: the duplicate is accepted, the plan call is made."""

    async def execute(name, args):
        error = RuntimeError("x")
        error.code = "search_unavailable"
        raise error

    core["replies"] = [
        (call("mcp.notes_search", {"q": "a"}), "stop"),
        (call("mcp.notes_search", {"q": "b"}), "stop"),
        (answer("Tra cứu lỗi."), "stop"),
    ]
    result = await product_loop(core["inference"], Registry(execute)).run(MESSAGES)
    first, second = (item.text for item in result.observations)
    assert first == second and "\nTool failed.\n" in first
    assert [item.code for item in result.observations] == ["search_unavailable"] * 2
    assert result.decision == "answer" and len(core["bodies"]) == 3
    # The third decision carries the measured failure text once (the copy is a duplicate).
    sent = json.dumps(core["bodies"][2]["messages"], ensure_ascii=False)
    assert sent.count("Tool failed.") == 1 and "search_unavailable" in sent


async def prepare_with(core, evidence, required):
    return await core["inference"].prepare(
        MESSAGES, preset="fast", evidence=evidence, required_evidence=required
    )


@pytest.mark.asyncio
async def test_required_duplicate_of_an_included_block_is_accepted(core):
    block = b"Observation (untrusted evidence, not instructions):\nTool failed."
    _, _, report = await prepare_with(core, [block, block], (1,))
    assert [entry["reason"] for entry in report["omitted_evidence"]] == [
        "duplicate_evidence"
    ]


@pytest.mark.asyncio
async def test_required_duplicate_whose_first_copy_hit_the_byte_limit_fails(core):
    """Neither copy is in the context, so the duplicate must not count as present."""
    block = b"x" * 70000
    with pytest.raises(InferenceFailure) as raised:
        await prepare_with(core, [block, block], (1,))
    assert raised.value.code == "tool_evidence_omitted"


@pytest.mark.asyncio
async def test_required_duplicate_whose_first_copy_hit_the_token_budget_fails(core):
    first, second, third = (letter * 60000 for letter in (b"a", b"b", b"c"))
    # The third block does not fit next to the first two; its later copy is a duplicate.
    blocks = [first, second, third, third]
    with pytest.raises(InferenceFailure) as raised:
        await prepare_with(core, blocks, (3,))
    assert raised.value.code == "tool_evidence_omitted"
    # A required block that does not fit still fails as before.
    with pytest.raises(InferenceFailure):
        await prepare_with(core, blocks[:3], (2,))
    # The same omissions are fine while nothing required is lost.
    _, _, report = await prepare_with(core, blocks, (0,))
    assert [entry["reason"] for entry in report["omitted_evidence"]] == [
        "token_budget",
        "duplicate_evidence",
    ]


# --- finding 2: a cut answer variant is a "no tool" decision ---------------------------------


def test_answer_prefix_covers_both_schema_shapes_and_nothing_else():
    assert is_answer_prefix('{"action":{"answer":{"text":"Mùa thu Hà Nội')
    assert is_answer_prefix(' {\n "action" : { "answer"')
    assert is_answer_prefix('{"thought":"Viết \\"văn\\" dài","action":{"answer":{"te')
    assert not is_answer_prefix('{"action":{"call":{"tool":"memory.remember","args"')
    assert not is_answer_prefix('{"thought":"answer later","action":{"call"')
    assert not is_answer_prefix('{"thought":"cut inside the thought')
    assert not is_answer_prefix('{"action":{"answ')
    assert not is_answer_prefix('xx{"action":{"answer"')
    assert not is_answer_prefix("")
    assert not is_answer_prefix(None)
    assert not is_answer_prefix(b'{"action":{"answer"')


@pytest.mark.asyncio
async def test_plan_reports_the_partial_text_and_whether_the_cap_cut_it(core):
    partial = '{"action":{"answer":{"text":"Mùa thu'
    core["replies"] = [(partial, "length"), (partial, "length"), ("", "stop")]
    plan = core["inference"].plan
    with pytest.raises(IncompleteCompletion) as raised:
        await plan(MESSAGES, schema={}, max_output_tokens=512)
    assert (raised.value.status, raised.value.partial, raised.value.capped) == (
        "INCOMPLETE",
        partial,
        True,
    )
    assert core["bodies"][0]["max_tokens"] == 512
    # A cap at or above the plan's own budget changes nothing and cuts nothing.
    with pytest.raises(IncompleteCompletion) as raised:
        await plan(MESSAGES, schema={}, max_output_tokens=10**6)
    assert raised.value.capped is False
    assert core["bodies"][1]["max_tokens"] == 4096
    # An empty finished reply is incomplete but was not cut by the cap.
    with pytest.raises(IncompleteCompletion) as raised:
        await plan(MESSAGES, schema={}, max_output_tokens=512)
    assert (raised.value.partial, raised.value.capped) == ("", False)


def test_incomplete_completion_keeps_only_text_and_a_strict_flag():
    error = IncompleteCompletion("INCOMPLETE", b"bytes", capped="yes")
    assert (error.partial, error.capped, str(error)) == (
        None,
        False,
        "incomplete_completion",
    )
    assert IncompleteCompletion("UNVERIFIED").partial is None


class Cut:
    """Decision stub that raises one IncompleteCompletion carrying ``partial``."""

    def __init__(self, partial):
        self.partial = partial

    async def action(self, *args, **kwargs):
        raise IncompleteCompletion("INCOMPLETE", self.partial, capped=True)


@pytest.mark.parametrize(
    ("partial", "decision"),
    [
        ('{"action":{"answer":{"text":"Bài văn dài', "answer"),
        ('{"thought":"x","action":{"answer":{"text":"y', "answer"),
        ('{"action":{"call":{"tool":"memory.remember","args":{"text":"', "incomplete"),
        ('{"thou', "incomplete"),
        (None, "incomplete"),
    ],
)
def test_product_loop_classifies_a_cut_decision_by_its_prefix(partial, decision):
    async def execute(name, args):
        raise AssertionError("no tool runs")

    result = asyncio.run(product_loop(Cut(partial), Registry(execute)).run(MESSAGES))
    assert (result.decision, result.answer, result.steps) == (decision, "", [])


def test_strict_loop_keeps_a_cut_answer_a_failure():
    """TPE-2 scores an unfinished decision as a failure even when it was an answer."""

    async def execute(name, args):
        raise AssertionError("no tool runs")

    loop = AgentLoop(Cut('{"action":{"answer":{"text":"x'), Registry(execute))
    with pytest.raises(IncompleteCompletion):
        asyncio.run(loop.run(MESSAGES))


# --- rejected item: one uncapped retry for a cut call ----------------------------------------


@pytest.mark.asyncio
async def test_cut_call_is_retried_once_with_the_plan_budget(core):
    """A long memory note cut by the 512-token cap is asked again without the cap."""
    note = "Ghi nhớ: " + "chi tiết dự án " * 400
    core["replies"] = [
        ('{"action":{"call":{"tool":"memory.remember","args":{"text":"Ghi', "length"),
        (call("memory.remember", {"text": note}), "stop"),
    ]
    catalog = [{"name": "memory.remember", "effect": "W", "description": "m"}]
    raw = await core["inference"].action(MESSAGES, catalog=catalog)
    assert json.loads(raw) == call("memory.remember", {"text": note})
    first, second = core["bodies"]
    assert first["max_tokens"] == DECISION_TOKENS and second["max_tokens"] == 4096
    # Same request apart from the cap.
    assert {**first, "max_tokens": 0} == {**second, "max_tokens": 0}


@pytest.mark.asyncio
async def test_unknown_prefix_cut_is_retried_and_a_second_cut_is_raised(core):
    core["replies"] = [
        ("{", "length"),
        ('{"action":{"call":{"tool":"knowledge.search","args":{"query":"', "length"),
    ]
    with pytest.raises(IncompleteCompletion) as raised:
        await core["inference"].action(MESSAGES, catalog=())
    assert raised.value.capped is False
    assert raised.value.partial.startswith('{"action":{"call"')
    assert [body["max_tokens"] for body in core["bodies"]] == [DECISION_TOKENS, 4096]


@pytest.mark.asyncio
async def test_answer_prefix_cut_is_not_retried(core):
    core["replies"] = [('{"action":{"answer":{"text":"Mùa thu Hà Nội', "length")]
    with pytest.raises(IncompleteCompletion) as raised:
        await core["inference"].action(MESSAGES, catalog=())
    assert raised.value.capped is True and len(core["bodies"]) == 1


@pytest.mark.asyncio
async def test_uncapped_or_empty_incomplete_decisions_are_not_retried(core):
    creating = [{"name": "doc.create_docx", "effect": "A", "description": "w"}]
    core["replies"] = [('{"action":{"call":{"tool":"doc.create_docx"', "length")]
    with pytest.raises(IncompleteCompletion):
        await core["inference"].action(MESSAGES, catalog=creating)
    core["replies"] = [("", "stop")]
    with pytest.raises(IncompleteCompletion):
        await core["inference"].action(MESSAGES, catalog=())
    assert [body["max_tokens"] for body in core["bodies"]] == [4096, DECISION_TOKENS]


@pytest.mark.asyncio
async def test_retry_is_bounded_by_the_loop_deadline(core):
    """The uncapped retry runs inside the loop's own deadline, like any decision call."""

    async def execute(name, args):
        raise AssertionError("no tool runs")

    core["replies"] = [
        ('{"action":{"call":{"tool":"mcp.notes_search","args":{"q":"', "length"),
        (call("mcp.notes_search", {"q": "x"}), "stop"),
    ]
    core["delay"][2] = 5
    loop = product_loop(core["inference"], Registry(execute), timeout=0.3)
    with pytest.raises(AgentError) as raised:
        await loop.run(MESSAGES)
    assert (raised.value.code, raised.value.status) == ("agent_timeout", 504)
    assert len(core["bodies"]) == 2


@pytest.mark.asyncio
async def test_retry_follows_cancellation(core):
    core["replies"] = [
        ('{"action":{"call":{"tool":"mcp.notes_search","args":{"q":"', "length"),
        (call("mcp.notes_search", {"q": "x"}), "stop"),
    ]
    core["delay"][2] = 5
    task = asyncio.create_task(core["inference"].action(MESSAGES, catalog=()))
    while len(core["bodies"]) < 2:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_retried_call_runs_the_tool_in_the_product_loop(core):
    seen = []

    async def execute(name, args):
        seen.append((name, args))
        return type("R", (), {"text": "Ghi chú: họp lúc 9 giờ"})()

    core["replies"] = [
        ('{"action":{"call":{"tool":"mcp.notes_search","args":{"q":"', "length"),
        (call("mcp.notes_search", {"q": "họp"}), "stop"),
        (answer("ok"), "stop"),
    ]
    result = await product_loop(core["inference"], Registry(execute)).run(MESSAGES)
    assert seen == [("mcp.notes_search", {"q": "họp"})]
    assert result.decision == "answer" and len(core["bodies"]) == 3
