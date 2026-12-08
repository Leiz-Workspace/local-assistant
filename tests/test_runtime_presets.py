"""
Tests for runtime presets and token budget.

These tests require no GPU or running Docker container.
They verify policy configuration, budgeting and payloads.
"""

import pytest

from apps.api.runtime.presets import (
    ANSWER_RESERVE,
    CONTEXT_LADDER,
    CONTEXT_RESERVE,
    CONTEXT_SIZE,
    PRESETS,
    THINKING_SAMPLING,
    PresetError,
    RuntimePreset,
    build_generation_params,
    calculate_budget,
    classify_completion,
    get_preset,
    presets_for,
)


def test_preset_definitions():
    fast = get_preset("fast")
    balanced = get_preset("balanced")
    deep = get_preset("deep")
    unlimited = get_preset("unlimited")

    assert fast.thinking is False
    assert fast.max_output == 4096

    assert balanced.thinking is True
    assert balanced.reasoning_budget == 1024
    assert balanced.max_output == 8192

    assert deep.thinking is True
    assert deep.reasoning_budget == 8192
    assert deep.max_output == 16384

    assert unlimited.thinking is True
    assert unlimited.reasoning_budget == -1
    assert unlimited.max_output is None


def test_invalid_preset():
    with pytest.raises(PresetError):
        get_preset("invalid")


@pytest.mark.parametrize(
    "preset,input_tokens,expected_output",
    [
        ("fast", 1000, 4096),
        ("balanced", 1000, 8192),
        ("deep", 1000, 16384),
        ("unlimited", 1000, 31512),
        ("fast", 30608, 1904),
    ],
)
def test_output_budget(
    preset,
    input_tokens,
    expected_output,
):
    plan = calculate_budget(
        preset=preset,
        input_tokens=input_tokens,
    )

    assert plan.max_tokens == expected_output


def test_balanced_requires_answer_reserve():
    with pytest.raises(PresetError):
        calculate_budget(
            preset="balanced",
            input_tokens=31100,
        )


def test_balanced_reasoning_plus_answer_reserve_boundary():
    """Balanced needs its 1024 reasoning tokens plus the answer reserve, exactly."""
    edge = CONTEXT_SIZE - CONTEXT_RESERVE - (1024 + ANSWER_RESERVE)
    assert calculate_budget(preset="balanced", input_tokens=edge).max_tokens == 1536
    with pytest.raises(PresetError):
        calculate_budget(preset="balanced", input_tokens=edge + 1)


def test_deep_requires_answer_reserve():
    with pytest.raises(PresetError):
        calculate_budget(
            preset="deep",
            input_tokens=30000,
        )


def test_custom_max_tokens():
    plan = calculate_budget(
        preset="fast",
        input_tokens=1000,
        requested_max_tokens=1024,
    )

    assert plan.max_tokens == 1024


def test_fast_disables_thinking():
    plan = calculate_budget(
        preset="fast",
        input_tokens=100,
    )

    params = build_generation_params(plan)

    assert params["max_tokens"] == 4096
    assert params["chat_template_kwargs"]["enable_thinking"] is False
    assert "thinking_budget_tokens" not in params
    # Fast keeps the caller's or the server's sampling.
    assert not {"temperature", "top_p", "top_k"} & set(params)


def test_balanced_reasoning_budget():
    plan = calculate_budget(
        preset="balanced",
        input_tokens=100,
    )

    params = build_generation_params(plan)

    assert params["max_tokens"] == 8192
    assert params["thinking_budget_tokens"] == 1024
    assert params["chat_template_kwargs"]["enable_thinking"] is True


def test_thinking_sampling_is_the_qwen_recommendation():
    assert THINKING_SAMPLING == {"temperature": 0.6, "top_p": 0.95, "top_k": 20}


@pytest.mark.parametrize("preset", ["balanced", "deep", "unlimited"])
def test_every_thinking_preset_carries_the_thinking_sampling(preset):
    params = build_generation_params(calculate_budget(preset=preset, input_tokens=100))
    assert params["chat_template_kwargs"]["enable_thinking"] is True
    assert {key: params[key] for key in THINKING_SAMPLING} == THINKING_SAMPLING
    assert type(params["top_k"]) is int


def test_thinking_sampling_is_copied_not_shared():
    params = build_generation_params(
        calculate_budget(preset="balanced", input_tokens=100)
    )
    params["temperature"] = 0
    assert THINKING_SAMPLING["temperature"] == 0.6


def test_deep_reasoning_budget():
    plan = calculate_budget(
        preset="deep",
        input_tokens=100,
    )

    params = build_generation_params(plan)

    assert params["max_tokens"] == 16384
    assert params["thinking_budget_tokens"] == 8192


def test_unlimited_reasoning_budget():
    plan = calculate_budget(
        preset="unlimited",
        input_tokens=100,
    )

    params = build_generation_params(plan)

    assert params["thinking_budget_tokens"] == -1


@pytest.mark.parametrize(
    "finish_reason,content,expected",
    [
        ("stop", "Hello", "PASS"),
        ("length", "", "INCOMPLETE"),
        ("stop", "", "INCOMPLETE"),
        ("tool_calls", "", "UNVERIFIED"),
    ],
)
def test_completion_classification(
    finish_reason,
    content,
    expected,
):
    response = {
        "choices": [
            {
                "finish_reason": finish_reason,
                "message": {
                    "content": content,
                },
            }
        ]
    }

    assert classify_completion(response) == expected


# Plan section 3.7: fast output, balanced (reasoning, output), deep (reasoning, output).
# Balanced reasoning is capped at a quarter of its output (measured 2026-12-08, roadmap 1.4).
PLAN_LADDER = {
    32768: (4096, (1024, 8192), (8192, 16384)),
    24576: (3072, (768, 6144), (6144, 12288)),
    16384: (2048, (512, 4096), (4096, 8192)),
}


def test_context_size_is_unchanged_and_owns_the_preset_budgets():
    """QW7 prepares the ladder without applying it: 32768 and the same budgets as before."""
    assert CONTEXT_SIZE == 32768
    assert PRESETS == presets_for(CONTEXT_SIZE)
    assert {
        name: (c.thinking, c.reasoning_budget, c.max_output)
        for name, c in PRESETS.items()
    } == {
        RuntimePreset.FAST: (False, None, 4096),
        RuntimePreset.BALANCED: (True, 1024, 8192),
        RuntimePreset.DEEP: (True, 8192, 16384),
        RuntimePreset.UNLIMITED: (True, -1, None),
    }


def test_ladder_matches_the_plan_largest_first():
    """The prepared rungs are exactly the plan's table, in descending order."""
    assert CONTEXT_LADDER == PLAN_LADDER
    assert list(CONTEXT_LADDER) == sorted(CONTEXT_LADDER, reverse=True)
    assert next(iter(CONTEXT_LADDER)) == CONTEXT_SIZE


@pytest.mark.parametrize("size", sorted(PLAN_LADDER))
def test_each_rung_scales_the_current_budgets(size):
    """Every finite budget shrinks in proportion to the context; Unlimited stays unbounded."""
    rung, current = presets_for(size), presets_for(CONTEXT_SIZE)
    for name in (RuntimePreset.FAST, RuntimePreset.BALANCED, RuntimePreset.DEEP):
        assert rung[name].thinking == current[name].thinking
        assert rung[name].max_output * CONTEXT_SIZE == current[name].max_output * size
        if current[name].reasoning_budget is None:
            assert rung[name].reasoning_budget is None
        else:
            assert (
                rung[name].reasoning_budget * CONTEXT_SIZE
                == current[name].reasoning_budget * size
            )
    assert rung[RuntimePreset.UNLIMITED] == current[RuntimePreset.UNLIMITED]


@pytest.mark.parametrize("size", sorted(PLAN_LADDER))
@pytest.mark.parametrize("preset", ["fast", "balanced", "deep"])
def test_each_rung_leaves_room_for_input_and_the_answer(size, preset):
    """At every rung the full output fits in half the context, after reasoning and the reserve."""
    config = presets_for(size)[RuntimePreset(preset)]
    assert config.max_output <= size // 2
    if config.reasoning_budget is not None:
        assert config.reasoning_budget + ANSWER_RESERVE <= config.max_output


@pytest.mark.parametrize("preset", ["fast", "balanced", "deep"])
def test_live_rung_budget_boundary(preset):
    """calculate_budget reads the live rung: full output up to the edge, one token less past it."""
    config = PRESETS[RuntimePreset(preset)]
    edge = CONTEXT_SIZE - CONTEXT_RESERVE - config.max_output
    plan = calculate_budget(preset=preset, input_tokens=edge)
    assert plan.max_tokens == config.max_output and plan.context_size == CONTEXT_SIZE
    plan = calculate_budget(preset=preset, input_tokens=edge + 1)
    assert plan.max_tokens == config.max_output - 1


@pytest.mark.parametrize(
    "size",
    [0, -1, 1, 20000, 32767, 32769, 65536, 32768.0, True, "32768", None, [32768]],
    ids=repr,
)
def test_presets_for_refuses_values_off_the_ladder(size):
    """Only exact integer rungs are accepted; bool, float and string forms are not."""
    with pytest.raises(PresetError, match="ladder rung"):
        presets_for(size)


def test_presets_for_returns_a_fresh_mapping():
    """Changing a returned mapping never changes the live presets."""
    rung = presets_for(CONTEXT_SIZE)
    rung.clear()
    assert get_preset("fast").max_output == 4096
    assert presets_for(CONTEXT_SIZE) == PRESETS
