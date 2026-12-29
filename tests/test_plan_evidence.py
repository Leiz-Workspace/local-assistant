"""Required evidence that repeats an earlier block, and a structured reply that was cut."""

import json

import httpx
import pytest

import apps.harness.inference as inference_module
from apps.harness.inference import IncompleteCompletion, ProductInference
from src.application.ports.inference import InferenceFailure
from src.application.services import context_composer

MESSAGES = [{"role": "user", "content": "Tìm giá vàng hôm nay"}]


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
    """Real prepare/plan against a scripted CORE; records every request body."""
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

    async def handler(request):
        if not request.url.path.endswith("/chat/completions"):
            return httpx.Response(404)
        state["bodies"].append(json.loads(request.content))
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


# --- duplicate evidence in prepare() --------------------------------------------------------


async def prepare_with(core, evidence, required):
    return await core["inference"].prepare(
        MESSAGES, preset="fast", evidence=evidence, required_evidence=required
    )


@pytest.mark.asyncio
async def test_required_duplicate_of_an_included_block_is_accepted(core):
    block = b"Tool result: web.search (failed):\nTool failed."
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


# --- a cut structured reply ----------------------------------------------------------------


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
