"""Roadmap 1.3: a computing request sees the calc rule on step 0, and the host proposes calc
when the model answers a message that is only an arithmetic expression."""

from types import SimpleNamespace

import pytest

from apps.harness.inference import (
    COMPUTE_FIRST_RULE,
    CREATE_ACTION_POLICY,
    COMPUTE_RULE,
    build_action_request,
    compute_first_step,
)
from src.application.services.agent_loop import AgentError, AgentLoop
from src.application.services.arithmetic_intent import (
    MAX_EXPRESSION_CHARS,
    arithmetic_expression,
)
from src.application.services.tool_registry import ToolRegistry
from tests.test_agent_create_tools import agent_client, answer, call
from tests.test_agent_turn_context import chat_body, record_actions
from tests.test_product_harness import PREFIX, bearer

BIG = "2349242235654 + 6243523642345"
SUM = str(2349242235654 + 6243523642345)
CALC = {"name": "calc", "effect": "R", "description": "Exact arithmetic."}
SEARCH = {"name": "web.search", "effect": "R", "description": "Search the web."}


def host_text(messages, catalog=(CALC, SEARCH), history=()):
    content, _, _ = build_action_request(
        [{"role": "user", "content": messages}]
        if isinstance(messages, str)
        else messages,
        catalog=list(catalog),
        action_history=list(history),
    )
    return content[-1]["content"]


# --- the expression the host may propose ---------------------------------------------------------


@pytest.mark.parametrize(
    "text, expression",
    [
        (BIG, BIG),
        (BIG + " = ?", BIG),
        ("Tính 12*7", "12*7"),
        ("12 x 7 bằng bao nhiêu?", "12 x 7"),
        ("what is 3+4?", "3+4"),
        ("(3+4)^2", "(3+4)^2"),
        ("Cho mình hỏi 2 + 2 là mấy vậy?", "2 + 2"),
        ("bạn ơi, 5*5 bằng mấy?", "5*5"),
        ("tính giúp mình 1,5 + 2,3 nhé", "1,5 + 2,3"),
        ("100 / 4 =", "100 / 4"),
        ("3 - -2", "3 - -2"),
        ("  " + BIG + "  ", BIG),
    ],
)
def test_a_message_that_is_only_an_expression_yields_it(text, expression):
    assert arithmetic_expression(text) == expression


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        None,
        42,
        "2024",
        "-5",
        "12 x",
        "x + 2",
        "(1+2",
        "1+2)",
        "0912-345-678",
        "2026-12-08",
        "8/12/2026",
        "8.12.2026",
        "Năm 2024 có bao nhiêu ngày?",
        "tính 15% của 200",
        "Giải thích 2+2",
        "2+2 và 3+3 khác nhau thế nào",
        "Tóm tắt báo cáo doanh thu quý 3",
        "1 + 2\n3 + 4",
        "İ 1+2",
    ],
)
def test_text_that_is_not_only_an_expression_yields_none(text):
    assert arithmetic_expression(text) is None


def test_the_expression_length_is_bounded():
    at_limit = "+".join(["1"] * (MAX_EXPRESSION_CHARS // 2)) + "1"
    assert len(at_limit) <= MAX_EXPRESSION_CHARS
    assert arithmetic_expression(at_limit) == at_limit
    over = at_limit + "+1"
    assert len(over) > MAX_EXPRESSION_CHARS
    assert arithmetic_expression(over) is None


# --- the calc rule on step 0 ---------------------------------------------------------------------


def test_step_zero_shows_the_compute_rule_for_a_big_sum():
    text = host_text(BIG)
    assert COMPUTE_FIRST_RULE in text and COMPUTE_RULE not in text
    # The rule comes before the tool list, like the other host rules.
    assert text.index(COMPUTE_FIRST_RULE) < text.index("[Host: available tools]")


@pytest.mark.parametrize(
    "text",
    ["Tính 15% của 200 nghìn", "Cộng giúp mình 12 và 30", "what is 3+4?", "(3+4)^2"],
)
def test_step_zero_shows_the_rule_for_requests_to_compute_with_digits(text):
    assert COMPUTE_FIRST_RULE in host_text(text)


@pytest.mark.parametrize(
    "text",
    [
        "Thủ đô của Pháp là gì?",
        "Năm 1945 có sự kiện gì?",
        "Tính toán là gì?",
        "Hôm nay thời tiết Huế thế nào?",
    ],
)
def test_step_zero_has_no_rule_without_a_request_to_compute(text):
    assert "[Host: calculation]" not in host_text(text)


def test_step_zero_has_no_rule_when_calc_is_not_offered():
    assert "[Host: calculation]" not in host_text(BIG, catalog=(SEARCH,))
    assert "[Host: calculation]" not in host_text(BIG, catalog=())


@pytest.mark.parametrize("state", ["completed", "failed"])
def test_after_an_executed_step_the_first_step_rule_is_gone(state):
    executed = [{"tool": "web.search", "state": state, "code": None}]
    assert not compute_first_step([{"role": "user", "content": BIG}], [CALC], executed)
    assert "[Host: calculation]" not in host_text(BIG, history=executed)


def test_after_a_completed_read_the_measured_rule_applies():
    read = [{"tool": "file.read_range", "state": "completed", "code": None}]
    text = host_text(BIG, history=read)
    assert COMPUTE_RULE in text and COMPUTE_FIRST_RULE not in text


def test_a_rejected_step_alone_keeps_the_first_step_rule():
    rejected = [
        {"tool": "web.fetch", "state": "rejected", "code": "fetch_url_untrusted"}
    ]
    assert COMPUTE_FIRST_RULE in host_text(BIG, history=rejected)


XLSX = {"name": "sheet.create_xlsx", "effect": "A", "description": "Create a sheet."}


@pytest.mark.parametrize(
    "text",
    ["Tạo file Excel tính tổng lương: 10, 20, 30", "Make a sheet that sums 10+20+30"],
)
def test_a_creation_step_gets_no_calc_first_rule(text):
    """The creation policy orders the step; calc stays offered without a rule putting it first."""
    catalog = (CALC, SEARCH, XLSX)
    messages = [{"role": "user", "content": text}]
    assert not compute_first_step(messages, list(catalog), [])
    host = host_text(text, catalog=catalog)
    assert "[Host: calculation]" not in host
    assert CREATE_ACTION_POLICY in host and '"calc"' in host


def test_search_then_compute_is_told_to_read_the_missing_numbers_first():
    """A price the message does not hold is read first; the rule never says call calc first."""
    text = "Tìm giá vàng hôm nay rồi tính 2 lượng bao nhiêu tiền"
    host = host_text(text)
    assert COMPUTE_FIRST_RULE in host
    read = COMPUTE_FIRST_RULE.index("read the missing numbers first")
    assert read < COMPUTE_FIRST_RULE.index("call calc now")
    assert "then answer" not in COMPUTE_FIRST_RULE
    assert "never add, multiply or average" in COMPUTE_FIRST_RULE


def test_only_the_latest_user_message_counts():
    messages = [
        {"role": "user", "content": BIG},
        {"role": "assistant", "content": SUM},
        {"role": "user", "content": "Cảm ơn, giải thích cách cộng?"},
    ]
    assert COMPUTE_FIRST_RULE not in host_text(messages)


# --- the host's calc proposal in the loop --------------------------------------------------------


class CalcRegistry:
    """calc (and optionally web.search) offered; calc returns the exact sum or fails."""

    def __init__(self, expression=BIG, offered=True, fail=False):
        self.calc_expression, self.offered, self.fail = expression, offered, fail
        self.executed = []

    def catalog(self):
        return (CALC, SEARCH) if self.offered else (SEARCH,)

    def get(self, name):
        effects = {"calc": "R", "web.search": "R"}
        return (
            SimpleNamespace(name=name, effect=effects[name])
            if name in effects
            else None
        )

    async def execute(self, name, args):
        self.executed.append((name, dict(args)))
        if self.fail:
            raise ValueError("invalid_tool_args")
        return SUM


class Scripted:
    """Return the scripted decisions in order and record each step's offered tools."""

    def __init__(self, *decisions):
        self.decisions, self.catalogs = list(decisions), []

    async def action(self, messages, *, catalog=(), **options):
        self.catalogs.append([item["name"] for item in catalog])
        return self.decisions.pop(0)


@pytest.mark.asyncio
async def test_a_direct_answer_to_a_big_sum_becomes_the_hosts_calc():
    registry = CalcRegistry()
    inference = Scripted(answer("8592765878000"), answer(SUM))
    result = await AgentLoop(inference, registry, decision_only=True).run(
        [{"role": "user", "content": BIG}]
    )
    assert registry.executed == [("calc", {"expression": BIG})]
    assert result.decision == "answer"
    assert result.steps == [{"index": 0, "tool": "calc", "state": "completed"}]
    assert [SUM in item.text for item in result.observations] == [True]
    # calc has no follow-up tools, so the next step offers none and the model answers.
    assert inference.catalogs == [["calc", "web.search"], []]


@pytest.mark.asyncio
async def test_the_model_calling_calc_itself_is_not_repeated():
    registry = CalcRegistry()
    inference = Scripted(call("calc", {"expression": BIG}), answer(SUM))
    result = await AgentLoop(inference, registry, decision_only=True).run(
        [{"role": "user", "content": BIG}]
    )
    assert registry.executed == [("calc", {"expression": BIG})]
    assert [step["tool"] for step in result.steps] == ["calc"]


@pytest.mark.asyncio
async def test_a_failed_calc_is_not_proposed_again():
    registry = CalcRegistry(fail=True)
    inference = Scripted(answer("?"), answer("Không tính được."))
    result = await AgentLoop(inference, registry, decision_only=True).run(
        [{"role": "user", "content": BIG}]
    )
    assert registry.executed == [("calc", {"expression": BIG})]
    assert result.steps == [{"index": 0, "tool": "calc", "state": "failed"}]
    assert result.decision == "answer" and len(inference.catalogs) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "registry",
    [
        CalcRegistry(expression=None),
        CalcRegistry(expression=""),
        CalcRegistry(offered=False),
    ],
)
async def test_without_an_expression_or_an_offered_calc_the_answer_stands(registry):
    inference = Scripted(answer("Paris."))
    result = await AgentLoop(inference, registry, decision_only=True).run(
        [{"role": "user", "content": "Thủ đô của Pháp là gì?"}]
    )
    assert result.decision == "answer" and result.steps == []
    assert registry.executed == []


@pytest.mark.asyncio
async def test_a_cut_answer_decision_also_becomes_the_hosts_calc():
    class Cut(Exception):
        partial = '{"action":{"answer":{"text":"85927'

    class CutThenAnswer:
        def __init__(self):
            self.calls = 0

        async def action(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise Cut()
            return answer(SUM)

    registry = CalcRegistry()
    result = await AgentLoop(
        CutThenAnswer(), registry, decision_only=True, incomplete=(Cut,)
    ).run([{"role": "user", "content": BIG}])
    assert registry.executed == [("calc", {"expression": BIG})]
    assert result.decision == "answer"


@pytest.mark.asyncio
async def test_a_cut_call_is_not_turned_into_calc():
    class Cut(Exception):
        partial = '{"action":{"call":{"tool":"web.search"'

    class CutInference:
        async def action(self, *args, **kwargs):
            raise Cut()

    registry = CalcRegistry()
    result = await AgentLoop(
        CutInference(), registry, decision_only=True, incomplete=(Cut,)
    ).run([{"role": "user", "content": BIG}])
    assert result.decision == "incomplete" and registry.executed == []


@pytest.mark.asyncio
async def test_propose_mode_stops_the_hosts_calc_for_approval():
    registry = CalcRegistry()
    loop = AgentLoop(
        Scripted(answer("x")), registry, mode="propose", decision_only=True
    )
    with pytest.raises(AgentError) as raised:
        await loop.run([{"role": "user", "content": BIG}])
    assert raised.value.code == "approval_required"
    assert raised.value.steps[-1]["tool"] == "calc"
    assert registry.executed == []


def test_the_registry_keeps_only_a_real_expression():
    def registry(value):
        return ToolRegistry(SimpleNamespace(), "owner", calc_expression=value)

    assert registry(" " + BIG + " ").calc_expression == BIG
    for value in (None, "", "   ", 12, ["1+1"]):
        assert registry(value).calc_expression is None


# --- the chat route --------------------------------------------------------------------------


def test_chat_answer_to_a_big_sum_runs_calc_on_the_host(
    auth_settings, tmp_path, monkeypatch
):
    """The model answers directly; the host runs calc and the reply is written from it."""
    client, inference = agent_client(tmp_path, monkeypatch, [], documents=False)
    seen = record_actions(inference, [answer("8592765878000"), answer(SUM)])
    with client:
        response = client.post(
            PREFIX + "/chat", headers=bearer(auth_settings), json=chat_body(BIG)
        )
    assert response.status_code == 200, response.text
    reply = response.json()
    assert reply["agent_steps"] == [{"index": 0, "tool": "calc", "state": "completed"}]
    assert "calc" in seen[0]["catalog"] and "calc" not in seen[1]["catalog"]
    ((_, final),) = inference.calls
    assert any(SUM.encode() in bytes(item) for item in final["evidence"])


def test_chat_answer_to_prose_with_numbers_stays_an_answer(
    auth_settings, tmp_path, monkeypatch
):
    client, inference = agent_client(tmp_path, monkeypatch, [], documents=False)
    record_actions(inference, [answer("Năm 1945.")])
    with client:
        response = client.post(
            PREFIX + "/chat",
            headers=bearer(auth_settings),
            json=chat_body("Năm 1945 có sự kiện gì?"),
        )
    assert response.status_code == 200, response.text
    assert response.json()["agent_steps"] == []
