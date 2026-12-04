"""Verify that coding-reasoning values closed by the decoding grammar bound are refused, never used as complete."""

import json

import httpx
import pytest

from src.application.ports.inference import InferenceFailure
from src.application.services.coding_workflow import SYSTEM, resolve_candidate
from src.infrastructure.inference.coding_reasoning import (
    MODE,
    SCHEMA,
    CodingReasoningAdapter,
    CodingReasoningV2Adapter,
    CodingRequest,
    CodingRequestV2,
    V2_MODE,
)
from src.infrastructure.inference.reasoning_profile import ReasoningProfileAdapter
from src.infrastructure.inference.structured_profile import StructuredProfileError

HEAD = '"""Describe a controlled utility."""\n\n\ndef sample(value):\n    """Return the supplied value."""\n    return value\n'


def python_file(chars, *, tail=""):
    """Build a described Python file of exactly the given character count, padded by comment lines."""
    body = HEAD
    while len(body) + len(tail) < chars:
        room = chars - len(body) - len(tail)
        body += ("#" + "x" * 78 + "\n")[:room] if room > 1 else "\n"
    value = body + tail
    assert len(value) == chars
    return value


def messages(content='{"issue":"Repair supplied utility","sources":[]}'):
    """Construct the two-message coding contract with authored user content."""
    return [dict(role="system", content=SYSTEM), dict(role="user", content=content)]


def workflow_content(target_source):
    """Mirror workflow_messages() for one target and one test without real files."""
    return json.dumps(
        dict(
            issue="Repair supplied utility",
            fixed_target="utility.py",
            sources=[
                dict(
                    path="utility.py",
                    role="target",
                    sha256="0" * 64,
                    source=target_source,
                ),
                dict(
                    path="test_utility.py",
                    role="test",
                    sha256="1" * 64,
                    source="pass\n",
                ),
            ],
            action_authority=False,
        ),
        ensure_ascii=False,
        allow_nan=False,
    )


def options(content=None, mode=MODE):
    """Return the exact named host-mode call for the adapter."""
    return dict(
        profile="core",
        messages=messages() if content is None else messages(content),
        preset=mode,
        temperature=0,
        max_tokens=2048,
    )


def transport(content, calls):
    """Serve native-shaped identity, token and completion fixtures returning the given raw content."""

    def handle(request):
        """Record the route and answer with a finite fixture."""
        calls.append(request.url.path)
        if request.url.path == "/apply-template":
            return httpx.Response(200, json=dict(prompt="authored template"))
        if request.url.path == "/tokenize":
            return httpx.Response(200, json=dict(tokens=list(range(20))))
        if request.url.path == "/v1/models":
            return httpx.Response(200, json=dict(data=[dict(id="qwen3.5-9b-core")]))
        return httpx.Response(
            200,
            json=dict(
                model="qwen3.5-9b-core",
                choices=[
                    dict(
                        message=dict(
                            role="assistant",
                            content=content,
                            reasoning_content="Authored separated reasoning.",
                        ),
                        finish_reason="stop",
                    )
                ],
                usage=dict(prompt_tokens=20, completion_tokens=160),
            ),
        )

    return httpx.MockTransport(handle)


def answer(replacement, plan=("Keep the API and correct the utility.",)):
    """Encode one candidate exactly as the model would emit it."""
    return json.dumps(dict(plan=list(plan), replacement=replacement))


async def run(content, *, adapter_class=CodingReasoningAdapter, mode=MODE):
    """Run one adapter call against a fixture and return the result and recorded routes."""
    calls = []
    adapter = adapter_class(transport=transport(content, calls))
    return await adapter.complete(**options(mode=mode)), calls


async def refused(content, *, adapter_class=CodingReasoningAdapter, mode=MODE):
    """Assert the existing coding failure path refuses the content after one generation."""
    calls = []
    adapter = adapter_class(transport=transport(content, calls))
    with pytest.raises(InferenceFailure) as error:
        await adapter.complete(**options(mode=mode))
    assert error.value.code == "coding_reasoning_failed"
    assert calls.count("/v1/chat/completions") == 1


@pytest.mark.parametrize("request_class", [CodingRequest, CodingRequestV2])
def test_grammar_bounds_sit_one_past_unchanged_host_bounds(request_class):
    """Send grammar bounds one past the host bounds and leave every other request byte unchanged."""
    assert SCHEMA["properties"]["replacement"]["maxLength"] == 4096
    assert SCHEMA["properties"]["plan"]["maxItems"] == 5
    assert SCHEMA["properties"]["plan"]["items"]["maxLength"] == 512
    attempt = request_class(messages())
    sent = attempt.payload(attempt.messages[1]["content"], (), False)
    grammar = sent["response_format"]["schema"]
    assert grammar["properties"]["replacement"]["maxLength"] == 4097
    assert grammar["properties"]["plan"]["maxItems"] == 6
    assert grammar["properties"]["plan"]["items"]["maxLength"] == 513
    assert json.loads(attempt.schema_bytes) == SCHEMA
    baseline = ReasoningProfileAdapter.payload(
        attempt, attempt.messages[1]["content"], (), False
    )
    baseline["messages"] = attempt.messages
    if request_class is CodingRequestV2:
        baseline["reasoning_budget_tokens"] = 1536
    restored = json.loads(json.dumps(sent))
    restored["response_format"]["schema"] = json.loads(attempt.schema_bytes)
    assert json.dumps(restored) == json.dumps(baseline)
    assert list(sent) == list(baseline)
    assert json.dumps(grammar).replace("4097", "4096").replace("513", "512").replace(
        '"maxItems": 6', '"maxItems": 5'
    ) == json.dumps(json.loads(attempt.schema_bytes))


@pytest.mark.asyncio
async def test_live_style_cut_replacement_of_long_file_is_refused():
    """A longer fixed file closed by the grammar at 4097 characters still parses but is refused."""
    fixed = python_file(6000)
    cut = fixed[:4097]
    resolve_candidate(answer(cut))
    await refused(answer(cut))


@pytest.mark.parametrize(
    "adapter_class,mode",
    [(CodingReasoningAdapter, MODE), (CodingReasoningV2Adapter, V2_MODE)],
)
@pytest.mark.asyncio
async def test_longest_host_valid_replacement_is_still_accepted(adapter_class, mode):
    """Keep a complete 4096-character replacement usable in both modes."""
    content = answer(python_file(4096))
    result, calls = await run(content, adapter_class=adapter_class, mode=mode)
    assert result.content == content
    assert calls.count("/v1/chat/completions") == 1


@pytest.mark.asyncio
async def test_escaped_astral_character_cannot_hide_a_grammar_cut():
    """Count an escaped surrogate pair as two grammar units, so a closed value stays refused."""
    replacement = python_file(4096, tail="# \U0001f600\n")
    assert len(replacement) == 4096
    content = answer(replacement)
    assert "\\ud83d\\ude00" in content
    resolve_candidate(content)
    await refused(content)


@pytest.mark.asyncio
async def test_plan_step_and_count_bounds():
    """Accept a 512-character step and five steps; refuse a 513-character step or a sixth step."""
    replacement = python_file(200)
    await run(answer(replacement, plan=["s" * 512]))
    await run(answer(replacement, plan=["step"] * 5))
    await refused(answer(replacement, plan=["s" * 513]))
    await refused(answer(replacement, plan=["step"] * 6))


@pytest.mark.parametrize("chars,allowed", [(4096, True), (4097, False)])
def test_target_source_over_replacement_bound_is_refused_before_request(chars, allowed):
    """Refuse a workflow target that no in-bound replacement could hold."""
    content = workflow_content(python_file(chars))
    if allowed:
        assert CodingRequest(messages(content)).messages[1]["content"] == content
    else:
        with pytest.raises(StructuredProfileError) as error:
            CodingRequest(messages(content))
        assert error.value.code == "input"


@pytest.mark.asyncio
async def test_long_target_never_reaches_the_model():
    """Refuse a long workflow target through the existing failure path with no network calls."""
    calls = []
    adapter = CodingReasoningAdapter(
        transport=transport(answer(python_file(200)), calls)
    )
    with pytest.raises(InferenceFailure) as error:
        await adapter.complete(**options(workflow_content(python_file(5000))))
    assert error.value.code == "coding_reasoning_failed"
    assert calls == []
