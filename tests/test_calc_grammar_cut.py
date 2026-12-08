"""A calc expression cut by the decoding grammar must be refused, never summed short.

Live audit 2026-12-04: the grammar bounded calc.expression to the host limit (256), so a
265-character sum over a 30-row sheet was cut to "... + 618750 + 60375", still parsed, and the
host reported 13477875 as its own result (true total 14101250). The grammar now admits one
character over the host bound, so a cut string is always longer than the host accepts.
"""

import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import chat_tools
from apps.harness.chat_tools import ToolFailure, calculate, number_text
from src.application.services.agent_loop import AgentLoop
from src.application.services.tool_registry import (
    ARGS_SCHEMAS,
    CALC_EXPRESSION_CHARS,
    ToolRegistry,
)

AMOUNTS = [
    306750, 157000, 594250, 583500, 115500, 391000, 570000, 587000, 643500, 518750,
    805250, 486750, 380250, 264500, 725500, 93250, 547750, 906250, 756750, 304000,
    130750, 178250, 165750, 441000, 995000, 792250, 358250, 618750, 603750, 80000,
]  # fmt: skip
GRAMMAR_MAX = ARGS_SCHEMAS["calc"]["properties"]["expression"]["maxLength"]


def code_of(expression):
    with pytest.raises(ToolFailure) as error:
        calculate(expression)
    return error.value.code


def grammar_cut(expression):
    """What constrained decoding emits when the model's string runs past the bound."""
    return expression[:GRAMMAR_MAX]


def long_sum(count):
    return " + ".join(str(AMOUNTS[n % len(AMOUNTS)]) for n in range(count))


def test_the_live_30_row_sum_is_computed_whole():
    expression = " + ".join(map(str, AMOUNTS))
    assert len(expression) == 265
    assert number_text(calculate(expression)[1]) == "14101250"


def test_grammar_bound_is_one_over_the_host_bound():
    assert GRAMMAR_MAX == chat_tools.CALC_INPUT_CHARS + 1
    assert CALC_EXPRESSION_CHARS == chat_tools.CALC_INPUT_CHARS


@pytest.mark.parametrize("count", [150, 160, 400])
def test_a_grammar_cut_sum_is_refused_wherever_it_lands(count):
    expression = long_sum(count)
    assert len(expression) > chat_tools.CALC_INPUT_CHARS
    for extra in range(0, 12):
        # Every cut position near the end: mid-number, after a space, after "+".
        cut = grammar_cut(expression)[: GRAMMAR_MAX - extra] + " " * extra
        cut = (cut + expression[len(cut) :])[:GRAMMAR_MAX]
        assert len(cut) == GRAMMAR_MAX
        assert code_of(cut) == "calc_too_complex"


def test_a_cut_after_a_space_never_strips_back_under_the_bound():
    body = long_sum(200)
    cut = body[: GRAMMAR_MAX - 1] + " "
    assert len(cut) == GRAMMAR_MAX and cut.rstrip() != cut
    assert code_of(cut) == "calc_too_complex"


def test_a_sum_that_fits_the_bound_is_exact():
    count = 1
    while len(long_sum(count + 1)) <= chat_tools.CALC_INPUT_CHARS:
        count += 1
    expression = long_sum(count)
    expected = sum(AMOUNTS[n % len(AMOUNTS)] for n in range(count))
    assert count >= 110
    assert number_text(calculate(expression)[1]) == str(expected)


@pytest.mark.parametrize(
    "expression",
    [
        "-" * 1023 + "1",
        "(" * 511 + "1" + ")" * 511,
        "+".join(["1"] * 512),
        "*".join(["9"] * 512),
        "2**" * 255 + "2",
        "1.000.000+" * 93,
        "sqrt(" * 200 + "1" + ")" * 200,
        "a" * 1024,
    ],
)
def test_maximal_expressions_end_fast_with_a_finite_outcome(expression):
    expression = expression[: chat_tools.CALC_INPUT_CHARS]
    started = time.process_time()
    try:
        calculate(expression)
    except ToolFailure as error:
        assert error.code.startswith("calc_")
    assert time.process_time() - started < 1.0


class Tools:
    async def run(self, owner, call, run_id):
        expression, value = calculate(call.argument)
        return SimpleNamespace(
            failed=False,
            code=None,
            evidence=f"{expression} = {number_text(value)}".encode(),
        )


class Scripted:
    def __init__(self, actions):
        self.actions = list(actions)

    async def action(self, messages, *, catalog=(), **_):
        return self.actions.pop(0)


@pytest.mark.asyncio
async def test_the_loop_reports_a_cut_calc_as_failed_and_shows_no_value():
    cut = grammar_cut(long_sum(200))
    loop = AgentLoop(
        Scripted(
            [
                {"action": {"call": {"tool": "calc", "args": {"expression": cut}}}},
                {"action": {"answer": {"text": "ok"}}},
            ]
        ),
        ToolRegistry(Tools(), uuid4()),
        mode="auto",
    )
    result = await loop.run([{"role": "user", "content": "Tính tổng các khoản"}])
    assert result.steps[0]["state"] == "failed"
    observation = result.observations[0]
    assert observation.code == "calc_too_complex"
    assert "=" not in observation.text


READ = {"tool": "file.read_range", "state": "completed", "code": None}
CALC = {"name": "calc", "effect": "R", "description": "calc"}


def host_text(catalog, history):
    from apps.harness.inference import build_action_request

    content, _, _ = build_action_request(
        [{"role": "user", "content": "Tính tổng các khoản trong tệp"}],
        catalog=catalog,
        action_history=history,
    )
    return content[-1]["content"]


@pytest.mark.parametrize(
    ("catalog", "history", "shown"),
    [
        ([CALC], [READ], True),
        ([CALC], [{**READ, "tool": "web.fetch"}], True),
        ([CALC], [{**READ, "tool": "file.grep"}], True),
        ([CALC], [{**READ, "tool": "knowledge.search"}], True),
        # Step 0, or calc not offered, or the read failed, or calc already ran.
        ([CALC], [], False),
        ([], [READ], False),
        ([{**CALC, "name": "file.grep"}], [READ], False),
        ([CALC], [{**READ, "state": "failed", "code": "tool_failed"}], False),
        ([CALC], [{**READ, "tool": "file.outline"}], False),
        (
            [CALC],
            [READ, {"tool": "calc", "state": "failed", "code": "calc_invalid"}],
            False,
        ),
    ],
)
def test_compute_rule_is_shown_only_when_calc_follows_a_completed_read(
    catalog, history, shown
):
    from apps.harness.inference import COMPUTE_RULE

    assert (COMPUTE_RULE in host_text(catalog, history)) is shown


def string_bound(tool, key):
    return ARGS_SCHEMAS[tool]["properties"][key]["maxLength"]


def test_every_cut_string_argument_is_refused_by_its_host_check(tmp_path):
    """A string the grammar closed at its bound is one past the host bound and never runs."""
    from src.application.services.harness_file_tools import MAX_PATTERN_BYTES
    from src.application.services.harness_memory import (
        HarnessMemoryStore,
        MAX_MEMORY_BYTES,
        MemoryError as StoreError,
    )
    from src.application.services.search_pipeline import (
        SearchPipelineError,
        validate_query,
    )
    from src.application.services.tool_registry import (
        PROMPT_CHARS,
        REQUEST_CHARS,
        creation_text,
    )
    from src.application.services.web_fetch_policy import WebFetchError, public_url

    cut = string_bound("web.search", "query")
    validate_query("a" * (cut - 1))
    with pytest.raises(SearchPipelineError):
        validate_query("a" * cut)
    cut = string_bound("web.fetch", "url")
    public_url("https://example.org/" + "a" * (cut - 1 - 20))
    with pytest.raises(WebFetchError):
        public_url("https://example.org/" + "a" * (cut - 20))
    assert string_bound("file.grep", "pattern") == MAX_PATTERN_BYTES + 1
    assert string_bound("knowledge.search", "query") == 4096 + 1
    assert string_bound("memory.remember", "text") == MAX_MEMORY_BYTES + 1
    store = HarnessMemoryStore(tmp_path)
    with pytest.raises(StoreError):
        store.add(uuid4(), "a" * (MAX_MEMORY_BYTES + 1), "fact", origin="explicit")
    for tool, key, limit in (
        ("doc.create_docx", "request", REQUEST_CHARS),
        ("image.generate", "prompt", PROMPT_CHARS),
    ):
        assert string_bound(tool, key) == limit + 1
        assert creation_text({key: "x" * limit}, key, limit) == "x" * limit
        with pytest.raises(ValueError):
            creation_text({key: "x" * (limit + 1)}, key, limit)


def test_no_integer_argument_carries_a_grammar_maximum():
    """A grammar maximum cuts digits (top_k 20 decodes as 2); the host bounds integers."""

    def integers(schema):
        for value in schema.get("properties", {}).values():
            if value.get("type") == "integer":
                yield value

    for name, schema in ARGS_SCHEMAS.items():
        for value in integers(schema):
            assert "maximum" not in value, name
    assert ARGS_SCHEMAS["knowledge.search"]["properties"]["file_ids"]["maxItems"] == 17


def test_a_creation_text_cut_after_escaped_astral_characters_is_refused():
    """Each escaped astral character is two grammar units but one Python character."""
    from src.application.services.tool_registry import REQUEST_CHARS, creation_text

    cut = "🙂" * 10 + "x" * (REQUEST_CHARS + 1 - 20)
    assert len(cut) <= REQUEST_CHARS
    with pytest.raises(ValueError):
        creation_text({"request": cut}, "request", REQUEST_CHARS)


def test_mcp_bounds_never_force_or_cut_a_value():
    from src.application.services.tool_registry import mcp_args_schema

    schema = mcp_args_schema(
        {
            "type": "object",
            "properties": {
                "n": {"type": "integer", "minimum": 10, "maximum": 50},
                "k": {"type": "integer", "minimum": 1},
                "s": {"type": "string", "minLength": 5, "maxLength": 8},
            },
            "required": ["n", "k", "s"],
        }
    )
    assert schema["properties"]["n"] == {"type": "integer"}
    assert schema["properties"]["k"] == {"type": "integer", "minimum": 1}
    assert schema["properties"]["s"] == {
        "type": "string",
        "minLength": 1,
        "maxLength": 17,
    }
