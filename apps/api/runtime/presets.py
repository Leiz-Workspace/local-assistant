"""
Local Assistant - Runtime Presets & Context Budget Manager.

Five user-facing presets:
    auto       : route to fast / balanced / deep
    fast       : thinking OFF, max output 4096
    balanced   : thinking ON, budget 1024, max output 8192
    deep       : thinking ON, budget 8192, max output 16384
    unlimited  : thinking ON, budget -1, output = remaining context

Auto is a routing policy, not a separate inference mode.
It cannot select Unlimited.

Every thinking preset samples with THINKING_SAMPLING, the model
card's recommendation for Qwen thinking mode.

CONTEXT_SIZE is the single context-size parameter of the stack:
the Aevra stack guard (scripts/aevra_stack.py) passes it to
llama-server as --ctx-size and refuses to start when
configs/models.yaml disagrees. The finite preset budgets follow it
through CONTEXT_LADDER. Changing a rung needs measurement and owner
approval (docs/AEVRA_STACKS_RUNBOOK.md, context ladder).

This module contains no HTTP or Docker operations.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any
import re


CONTEXT_SIZE = 32768
CONTEXT_RESERVE = 256
ANSWER_RESERVE = 512


class PresetError(ValueError):
    """Invalid preset or insufficient context budget."""


class RuntimePreset(str, Enum):
    AUTO = "auto"
    FAST = "fast"
    BALANCED = "balanced"
    DEEP = "deep"
    UNLIMITED = "unlimited"


@dataclass(frozen=True)
class PresetConfig:
    name: RuntimePreset
    thinking: bool
    reasoning_budget: int | None
    max_output: int | None


# Allowed context sizes, largest first, with the finite preset budgets
# for each: fast output, balanced (reasoning, output), deep (reasoning,
# output). Only 32768 is in use; the others are prepared and need an
# S8 VRAM measurement, a D14 and TPE-2 S/M rerun and owner approval
# before CONTEXT_SIZE moves to them. A q8_0 KV cache, the step after
# 24576, is a llama-server flag and leaves these budgets unchanged.
# The balanced reasoning budget is a quarter of its output: measured
# 2026-12-08 on build b11557, llama.cpp cuts thinking at exactly the
# budget sent and Qwen3.5-9B fills it (256 -> 256, 1024 -> 1024 and
# 4096 -> 4096 reasoning tokens, 12 s / 21 s / 64 s, same answer), so
# 4096 spent about a minute thinking on a short word problem.
CONTEXT_LADDER = {
    32768: (4096, (1024, 8192), (8192, 16384)),
    24576: (3072, (768, 6144), (6144, 12288)),
    16384: (2048, (512, 4096), (4096, 8192)),
}

# Sampling for thinking mode recommended on the Qwen3.5 model card.
# Without it the server defaults apply (temperature 0.8, top_k 40).
THINKING_SAMPLING = {"temperature": 0.6, "top_p": 0.95, "top_k": 20}


def presets_for(
    context_size: int,
) -> dict[RuntimePreset, PresetConfig]:
    """Return the concrete presets for one rung of the context ladder."""

    if type(context_size) is not int or context_size not in CONTEXT_LADDER:
        raise PresetError(f"Context size {context_size!r} is not a ladder rung")

    fast, balanced, deep = CONTEXT_LADDER[context_size]

    return {
        RuntimePreset.FAST: PresetConfig(RuntimePreset.FAST, False, None, fast),
        RuntimePreset.BALANCED: PresetConfig(RuntimePreset.BALANCED, True, *balanced),
        RuntimePreset.DEEP: PresetConfig(RuntimePreset.DEEP, True, *deep),
        RuntimePreset.UNLIMITED: PresetConfig(RuntimePreset.UNLIMITED, True, -1, None),
    }


PRESETS = presets_for(CONTEXT_SIZE)


@dataclass(frozen=True)
class TokenPlan:
    preset: RuntimePreset
    input_tokens: int
    max_tokens: int
    thinking: bool
    reasoning_budget: int | None
    context_size: int


@dataclass(frozen=True)
class AutoDecision:
    preset: RuntimePreset
    source: str


def get_preset(
    name: RuntimePreset | str,
) -> PresetConfig:
    """Resolve a concrete preset, never Auto."""

    try:
        selected = RuntimePreset(name)
    except ValueError as exc:
        raise PresetError(f"Unknown runtime preset: {name}") from exc

    if selected == RuntimePreset.AUTO:
        raise PresetError("Auto must be resolved before token budgeting")

    return PRESETS[selected]


def classify_simple_request(
    messages: list[dict[str, Any]],
) -> AutoDecision | None:
    """
    Fast-path only for standalone, unambiguous greetings.

    Do not use substring keywords such as:
        'code', 'math', 'explain', 'analyze'.

    Only one user message and no prior context qualifies.
    """

    if len(messages) != 1:
        return None

    message = messages[0]

    if message.get("role") != "user":
        return None

    content = message.get("content")

    if not isinstance(content, str):
        return None

    normalized = re.sub(
        r"[!.?。！？\s]+$",
        "",
        content.strip().lower(),
    )

    greetings = {
        "hi",
        "hello",
        "hey",
        "xin chào",
        "chào",
        "chào bạn",
    }

    if normalized in greetings:
        return AutoDecision(
            preset=RuntimePreset.FAST,
            source="simple_greeting_rule",
        )

    return None


def parse_classifier_output(
    content: str,
) -> RuntimePreset | None:
    """
    Accept only one exact label.

    No substring matching: 'deep explanation' is invalid.
    Malformed or ambiguous responses trigger fallback.
    """

    label = content.strip().lower()

    mapping = {
        "fast": RuntimePreset.FAST,
        "balanced": RuntimePreset.BALANCED,
        "deep": RuntimePreset.DEEP,
    }

    return mapping.get(label)


def calculate_budget(
    *,
    preset: RuntimePreset | str,
    input_tokens: int,
    requested_max_tokens: int | None = None,
    context_size: int = CONTEXT_SIZE,
    reserve: int = CONTEXT_RESERVE,
    answer_reserve: int = ANSWER_RESERVE,
) -> TokenPlan:
    """
    Calculate safe output capacity.

    input_tokens must be counted with llama.cpp tokenizer.

    For finite reasoning budgets, require room for:
        hard reasoning budget + minimum answer reserve.

    This reserves capacity mathematically; it does not
    guarantee reasoning correctness or answer length.
    """

    config = get_preset(preset)

    if input_tokens < 0:
        raise PresetError("input_tokens cannot be negative")

    if context_size <= 0 or reserve < 0:
        raise PresetError("Invalid context configuration")

    if answer_reserve <= 0:
        raise PresetError("Invalid answer reserve")

    if requested_max_tokens is not None and requested_max_tokens <= 0:
        raise PresetError("max_tokens must be greater than zero")

    available = context_size - input_tokens - reserve

    if available < answer_reserve:
        raise PresetError(
            "Insufficient context for a final answer. "
            f"Available output tokens: {max(0, available)}"
        )

    ceiling = config.max_output if config.max_output is not None else available

    max_tokens = min(available, ceiling)

    if requested_max_tokens is not None:
        max_tokens = min(
            max_tokens,
            requested_max_tokens,
        )

    if max_tokens < answer_reserve:
        raise PresetError(
            "Requested output limit is smaller than the minimum answer reserve"
        )

    if (
        config.thinking
        and config.reasoning_budget is not None
        and config.reasoning_budget >= 0
    ):
        minimum_required = config.reasoning_budget + answer_reserve

        if max_tokens < minimum_required:
            raise PresetError(
                f"Preset {config.name.value} needs at least "
                f"{minimum_required} output tokens; "
                f"only {max_tokens} available. "
                "Shorten history or select a lower preset."
            )

    return TokenPlan(
        preset=config.name,
        input_tokens=input_tokens,
        max_tokens=max_tokens,
        thinking=config.thinking,
        reasoning_budget=config.reasoning_budget,
        context_size=context_size,
    )


def build_generation_params(
    plan: TokenPlan,
) -> dict[str, Any]:
    """
    Build request-level llama.cpp parameters.

    thinking_budget_tokens is backend-specific; build b11557
    honours it as a hard cut (measured 2026-12-08). A thinking
    plan also carries THINKING_SAMPLING. A caller may still set
    its own temperature afterwards and it wins (llama_gateway's
    explicit temperature, the structured plan's 0); top_p and
    top_k always stay.
    """

    params: dict[str, Any] = {
        "max_tokens": plan.max_tokens,
        "chat_template_kwargs": {
            "enable_thinking": plan.thinking,
        },
    }

    if plan.thinking:
        params["thinking_budget_tokens"] = plan.reasoning_budget
        params.update(THINKING_SAMPLING)

    return params


def classify_completion(
    response: dict[str, Any],
) -> str:
    """Classify non-streaming, text-only completions."""

    choices = response.get("choices")

    if not isinstance(choices, list) or not choices:
        return "ERROR"

    choice = choices[0]

    if not isinstance(choice, dict):
        return "ERROR"

    finish_reason = choice.get("finish_reason")

    if finish_reason == "length":
        return "INCOMPLETE"

    if finish_reason != "stop":
        return "UNVERIFIED"

    message = choice.get("message")

    if not isinstance(message, dict):
        return "ERROR"

    content = message.get("content")

    if isinstance(content, str) and content.strip():
        return "PASS"

    return "INCOMPLETE"
