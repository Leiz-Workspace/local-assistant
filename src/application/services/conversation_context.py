"""Select intact conversation turns and fit them to the existing tokenizer budget."""

import logging
from collections.abc import Awaitable, Callable

from apps.api.runtime.presets import PresetError, calculate_budget
from src.application.ports.inference import InferenceFailure

logger = logging.getLogger(__name__)
Message = dict[str, str]


def turn_start(messages: list[Message], turn_rows: int | None = None) -> int | None:
    """Where the current turn starts, or None: ``turn_rows`` from the end, else the newest
    user message."""
    if turn_rows is not None:
        index = len(messages) - turn_rows
        return index if 0 <= index and messages[index]["role"] == "user" else None
    for index in range(len(messages) - 1, -1, -1):
        if messages[index]["role"] == "user":
            return index
    return None


def select_whole_turns(
    messages: list[Message], max_messages: int, *, turn_rows: int | None = None
) -> list[Message]:
    """Retain system instructions, newest complete pairs and the current user turn.

    The current turn starts at the newest user message and runs to the end: for a
    text turn that is just the user message, for an O3 agent turn (ADR-212 §5.1) it
    also carries the assistant tool-call rows and role `tool` results after it, and
    it is never trimmed. History is everything before that turn; pairing stays
    adjacency-decided (ADR-206 golden), so an unpaired row mid-history stays
    uncounted and the newest complete pairs up to the window are kept.

    A host reminder inside an agent turn is a user message too. The loop then passes
    ``turn_rows``, how many rows its turn has, or the reminder would start the turn and the
    tool results before it would be dropped as history.
    """
    current = turn_start(messages, turn_rows)
    if (
        current is None
        or current == len(messages) - 1
        and messages[-1]["role"] != "user"
    ):
        raise InferenceFailure(
            "Context must end with the current user turn.",
            code="invalid_context",
            status_code=422,
        )
    for message in messages[current + 1 :] if turn_rows is None else ():
        # Only an O3 agent turn's rows (native tool calls or a result) may follow the
        # newest user message; a plain trailing assistant turn is not a current turn.
        if message["role"] == "tool":
            continue
        if message["role"] != "assistant" or "tool_calls" not in message:
            raise InferenceFailure(
                "Context must end with the current user turn.",
                code="invalid_context",
                status_code=422,
            )
    systems = [message for message in messages if message["role"] == "system"]
    history = [message for message in messages[:current] if message["role"] != "system"]
    turns = []
    for index in range(len(history) - 1):
        if (
            history[index]["role"] == "user"
            and history[index + 1]["role"] == "assistant"
        ):
            turns.append(history[index : index + 2])
    keep = max(0, (max_messages - 1) // 2)
    selected = turns[-keep:] if keep else []
    result = (
        systems
        + [message for turn in selected for message in turn]
        + messages[current:]
    )
    logger.info(
        "conversation_context_selected messages=%d dropped=%d",
        len(result),
        len(messages) - len(result),
    )
    return result


async def fit_token_budget(
    messages: list[Message],
    *,
    preset: str,
    max_tokens: int | None,
    count_tokens: Callable[[list[Message]], Awaitable[int]],
    turn_rows: int | None = None,
) -> list[Message]:
    """Drop oldest complete pairs until template/tokenizer budgeting accepts the context.

    The current turn (from the newest user message to the end — a text turn or an O3
    agent turn with role `tool` rows, or the last ``turn_rows`` rows) is never a trim
    candidate; only history pairs before it are dropped, two messages at a time.
    """
    try:
        calculate_budget(preset=preset, input_tokens=0, requested_max_tokens=max_tokens)
    except PresetError as error:
        raise InferenceFailure(
            "Requested output budget is invalid.",
            code="invalid_token_budget",
            status_code=422,
        ) from error
    systems = [message for message in messages if message["role"] == "system"]
    history = [message for message in messages if message["role"] != "system"]
    current = turn_start(history, turn_rows)
    if current is None:
        current = len(history)
    while True:
        candidate = systems + history
        tokens = await count_tokens(candidate)
        try:
            calculate_budget(
                preset=preset, input_tokens=tokens, requested_max_tokens=max_tokens
            )
            logger.info(
                "conversation_context_budgeted input_tokens=%d messages=%d",
                tokens,
                len(candidate),
            )
            return candidate
        except PresetError as error:
            if current < 2:
                raise InferenceFailure(
                    "System instructions and current message exceed context capacity.",
                    code="context_overflow",
                    status_code=422,
                ) from error
            history = history[2:]
            current -= 2
            logger.info("conversation_context_trimmed removed_messages=2")
