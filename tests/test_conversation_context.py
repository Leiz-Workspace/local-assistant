"""Test intact turn selection and exact token-budget context fitting."""

import logging

import pytest

from src.application.ports.inference import InferenceFailure
from src.application.services.conversation_context import (
    fit_token_budget,
    select_whole_turns,
)

logger = logging.getLogger(__name__)


def message(role, content):
    """Build one text-only context message for deterministic assertions."""
    return {"role": role, "content": content}


def test_selection_preserves_system_and_complete_turns():
    """Discard failed user turns and dangling assistants while preserving newest pairs."""
    system = message("system", "Keep this instruction")
    current = message("user", "Current")
    history = [
        system,
        message("assistant", "dangling"),
        message("user", "failed"),
        message("user", "old"),
        message("assistant", "old reply"),
        message("user", "new"),
        message("assistant", "new reply"),
        current,
    ]
    assert select_whole_turns(history, 4) == [system, *history[-3:]]
    assert select_whole_turns(history, 1) == [system, current]
    logger.info("whole_turn_selection_verified")


@pytest.mark.parametrize("messages", [[], [message("assistant", "invalid")]])
def test_context_requires_current_user(messages):
    """Reject malformed contexts instead of guessing which message is current."""
    with pytest.raises(InferenceFailure) as error:
        select_whole_turns(messages, 24)
    assert error.value.code == "invalid_context"


def test_o3_agent_turn_rides_with_its_user_message():
    """An O3 turn (assistant tool calls and role tool results after the newest user
    message) stays whole and untrimmed; history before it pairs as before (ADR-212 §5.1)."""
    system = message("system", "Keep this instruction")
    context = [
        system,
        message("user", "old"),
        message("assistant", "old reply"),
        message("user", "Find the contract deadline"),
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "0.0", "type": "function"}],
        },
        {"role": "tool", "content": "row", "tool_call_id": "0.0"},
    ]
    assert select_whole_turns(context, 4) == context
    # The window caps history pairs only; the agent turn itself is never trimmed.
    assert select_whole_turns(context, 2) == [system, *context[3:]]


def test_o3_agent_turn_rejects_rows_it_cannot_own():
    """A row that is neither the newest user message nor an agent-turn row is rejected."""
    with pytest.raises(InferenceFailure) as error:
        select_whole_turns(
            [
                message("user", "task"),
                {"role": "tool", "content": "x", "tool_call_id": "1.0"},
                message("user", "again"),
                message("system", "late system"),
            ],
            24,
        )
    assert error.value.code == "invalid_context"
    with pytest.raises(InferenceFailure) as error:
        select_whole_turns(
            [
                message("user", "task"),
                message("assistant", "spoke"),
                message("system", "late system"),
            ],
            24,
        )
    assert error.value.code == "invalid_context"


@pytest.mark.asyncio
async def test_a_host_reminder_stays_inside_the_turn_it_is_told():
    """With ``turn_rows`` the reminder does not make the turn's own rows history."""
    system = message("system", "system")
    turn = [
        message("user", "task"),
        {"role": "assistant", "content": "", "tool_calls": [{"id": "0.0"}]},
        {"role": "tool", "content": "row", "tool_call_id": "0.0"},
        message("assistant", "draft"),
        message("user", "[Host] reminder"),
    ]
    context = [system, message("user", "old"), message("assistant", "reply"), *turn]
    assert select_whole_turns(context, 24, turn_rows=5) == context
    assert select_whole_turns(context, 1, turn_rows=5) == [system, *turn]

    async def count_tokens(candidate):
        return 32768 if len(candidate) > 6 else 32000

    assert await fit_token_budget(
        context, preset="fast", max_tokens=512, count_tokens=count_tokens, turn_rows=5
    ) == [system, *turn]
    with pytest.raises(InferenceFailure):
        select_whole_turns(context, 24, turn_rows=4)


@pytest.mark.asyncio
async def test_budget_never_trims_the_agent_turn():
    """The role `tool` rows of the current turn are not trim candidates; only history pairs go."""
    system = message("system", "system")
    context = [
        system,
        message("user", "old"),
        message("assistant", "reply"),
        message("user", "task"),
        {"role": "tool", "content": "row", "tool_call_id": "0.0"},
    ]
    calls = []

    async def count_tokens(candidate):
        """Overflow until the old pair is gone, then fit."""
        calls.append(len(candidate))
        return 32768 if len(candidate) > 3 else 32000

    assert await fit_token_budget(
        context, preset="fast", max_tokens=512, count_tokens=count_tokens
    ) == [system, *context[3:]]
    assert calls == [5, 3]


@pytest.mark.asyncio
async def test_budget_drops_whole_pairs_and_keeps_system():
    """Use the supplied tokenizer count rather than text length to decide trimming."""
    system = message("system", "system")
    current = message("user", "current")
    context = [system, message("user", "old"), message("assistant", "reply"), current]
    calls = []

    async def count_tokens(candidate):
        """Simulate template token counts crossing the exact 32K boundary."""
        calls.append(candidate.copy())
        return 32700 if len(candidate) == 4 else 32000

    assert await fit_token_budget(
        context, preset="fast", max_tokens=512, count_tokens=count_tokens
    ) == [system, current]
    assert calls == [context, [system, current]]
    assert context[1]["content"] == "old"


@pytest.mark.asyncio
async def test_current_message_overflow_is_controlled():
    """Keep system and current input intact even when they cannot fit."""

    async def count_tokens(candidate):
        """Return an overflowing count for irreducible input."""
        return 32768

    with pytest.raises(InferenceFailure) as error:
        await fit_token_budget(
            [message("system", "system"), message("user", "huge")],
            preset="fast",
            max_tokens=512,
            count_tokens=count_tokens,
        )
    assert error.value.status_code == 422
    assert error.value.code == "context_overflow"


@pytest.mark.asyncio
async def test_invalid_output_budget_does_not_trim_history():
    """Reject intrinsic preset/output conflicts before counting or dropping turns."""

    async def count_tokens(candidate):
        """Fail if an invalid request reaches tokenization."""
        pytest.fail("Invalid output budget must be rejected before tokenization")

    with pytest.raises(InferenceFailure) as error:
        await fit_token_budget(
            [message("user", "current")],
            preset="balanced",
            max_tokens=512,
            count_tokens=count_tokens,
        )
    assert error.value.code == "invalid_token_budget"
