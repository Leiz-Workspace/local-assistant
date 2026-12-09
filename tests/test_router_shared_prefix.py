"""The decision request is append_host_blocks(compose_decision_base(...)); the router shares it.

ADR-210 §10.2: ``build_action_request`` was split once, behaviour-preserving. Fifty step
inputs recorded along the TPE-2 oracle path are rebuilt both ways and checked against the
P4 digest fixture, which was generated from untouched origin/production code, so the split
is byte-equal to the function before it. The router request is the same base plus
ROUTER_BLOCK, and both requests reach ``plan()`` with the same composer context.
"""

import asyncio
import json

import pytest

from apps.harness import inference
from apps.harness.inference import (
    ROUTER_BLOCK,
    append_host,
    append_host_blocks,
    build_action_request,
    compose_decision_base,
    decision_tokens,
    router_block,
    router_request,
)
from benchmarks.scripts import tpe2_request_digests as digests
from src.application.services.capability_router import route_groups

CORPUS = 50
GROUPS = route_groups(image=True, documents=("docx", "pdf"), compute=True, memory=True)


class Recorder(digests.OracleInference):
    """The oracle stand-in that also keeps each step's build_action_request inputs."""

    def __init__(self, case):
        super().__init__(case)
        self.inputs = []

    async def action(self, messages, **options):
        refused = inference.unread_check_needed(
            messages, options.get("catalog", ()), options.get("action_history", ())
        ) and inference.refused_link_verb(messages)
        self.inputs.append(
            (
                [dict(item) for item in messages],
                dict(
                    catalog=list(options.get("catalog", ())),
                    observations=list(options.get("observations", ())),
                    action_history=list(options.get("action_history", ())),
                    skill_catalog=options.get("skill_catalog", ()),
                    attachments=list(options.get("attachments") or ()),
                    thought=options.get("thought") is True,
                    recency=options.get("recency") is True,
                    refused=refused,
                ),
            )
        )
        return await super().action(messages, **options)


def recorded_corpus():
    """Fifty (case_id, step, messages, options) inputs spread over strata, multi-step first."""
    by_stratum = {}
    for case in digests.all_cases():
        by_stratum.setdefault(case.stratum, []).append(case)
    # Round robin over every stratum, so later steps, history and attachments all appear.
    chosen = []
    for index in range(max(len(items) for items in by_stratum.values())):
        chosen += [items[index] for items in by_stratum.values() if index < len(items)]
    corpus = []
    for case in chosen:
        history = digests.runner.CONTEXT_HISTORY.get(case.case_id, [])
        registry = digests.default_registry(case, history)
        recorder = Recorder(case)
        loop = digests.AgentLoop(
            recorder, registry, mode="auto", max_steps=4, timeout=60
        )
        try:
            asyncio.run(
                loop.run(
                    [
                        *history,
                        {"role": "user", "content": digests.runner.prompt_for(case)},
                    ],
                    now=digests.NOW,
                )
            )
        except digests.AgentError:
            pass
        for step, (messages, options) in enumerate(recorder.inputs):
            corpus.append((case.case_id, step, messages, options))
        if len(corpus) >= CORPUS:
            break
    return corpus[:CORPUS]


@pytest.fixture(scope="module")
def corpus():
    return recorded_corpus()


@pytest.fixture(scope="module")
def recorded():
    return json.loads(digests.FIXTURE.read_text(encoding="utf-8"))["cases"]


def test_corpus_has_fifty_inputs_with_later_steps_and_history(corpus):
    assert len(corpus) == CORPUS
    assert any(step > 0 for _, step, _, _ in corpus)
    assert any(len(messages) > 1 for _, _, messages, _ in corpus)
    assert len({case_id for case_id, *_ in corpus}) >= 20


def test_split_is_byte_equal_to_the_base_function(corpus, recorded):
    for case_id, step, messages, options in corpus:
        whole = build_action_request(messages, **options)
        split = append_host_blocks(compose_decision_base(messages), **options)
        assert whole == split, (case_id, step)
        content, schema, evidence = split
        digest = digests.step_digest(
            content, schema, evidence, decision_tokens(options["catalog"])
        )
        # The P4 fixture was computed by the pre-split function on origin/production.
        assert digest == recorded[case_id]["steps"][step], (case_id, step)


def test_compose_decision_base_is_a_copy_and_never_mutated(corpus):
    for _, _, messages, options in corpus[:10]:
        snapshot = json.dumps(messages, ensure_ascii=False)
        base = compose_decision_base(messages)
        assert base == messages and base is not messages
        assert all(a is not b for a, b in zip(base, messages))
        append_host_blocks(base, **options)
        router_request(messages, GROUPS)
        assert json.dumps(base, ensure_ascii=False) == snapshot
        assert json.dumps(messages, ensure_ascii=False) == snapshot


def test_router_request_is_the_base_plus_the_router_block(corpus):
    for case_id, step, messages, options in corpus:
        base = compose_decision_base(messages)
        routed = router_request(messages, GROUPS)
        assert routed == append_host(base, router_block(GROUPS)), case_id
        if step:
            continue
        decision, _, _ = build_action_request(messages, **options)
        # Everything before the last user message is shared, and the last message shares the
        # user's own words and the separator; only the host suffix differs.
        assert routed[:-1] == decision[:-1]
        head = messages[-1]["content"] + "\n\n"
        assert routed[-1]["content"].startswith(head)
        assert decision[-1]["content"].startswith(head)
        assert routed[-1]["content"][len(head) :].startswith(ROUTER_BLOCK)


def test_router_block_lists_the_enum_and_only_routable_skill_rows():
    rows = ({"name": "a", "description": "da"}, {"name": "b", "description": "db"})
    groups = route_groups(skills=("a",))
    text = router_block(groups, rows)
    assert text.startswith(ROUTER_BLOCK + "\n")
    assert '["none","skill:a"]' in text
    assert '"da"' in text and '"db"' not in text
    assert "Skills" not in router_block(("none",), rows)


def test_router_and_step0_decision_reach_plan_with_the_same_context():
    calls = []

    class Recording(inference.ProductInference):
        async def plan(self, messages, **options):
            calls.append((messages, options))
            if options["schema"].get("required") == ["group", "deliberate"]:
                return '{"group":"none","deliberate":false}', {}
            return '{"action":{"answer":{"text":"ok"}}}', {}

    messages = [
        {"role": "user", "content": "Thủ đô Pháp?"},
        {"role": "assistant", "content": "Paris."},
        {"role": "user", "content": "Mấy giờ rồi, và dân số ở đó?"},
    ]
    context = dict(
        memory="m",
        skill="s",
        instructions="i",
        compact={"x": 1},
        turn_tools=({"t": 1},),
        decision_history_policy="p",
        now=digests.NOW,
    )
    product = Recording()
    asyncio.run(product.route(messages, groups=GROUPS, attachments=[b"att"], **context))
    asyncio.run(product.action(messages, catalog=(), attachments=[b"att"], **context))
    (router_messages, router_options), (decision_messages, decision_options) = calls
    for key in ("schema", "max_output_tokens"):
        router_options.pop(key)
        decision_options.pop(key)
    assert router_options == decision_options
    assert router_options["evidence"] == [b"att"]
    assert router_options["clock_time"] is True
    assert router_messages[:-1] == decision_messages[:-1]
