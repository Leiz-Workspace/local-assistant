"""ADR-203 §16 as amended by ADR-207: a stopped memory.remember call becomes a host memory proposal."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import routes
from src.application.services import agent_loop
from src.application.services.agent_loop import HOST_CALL_ID, AgentError, AgentLoop
from src.application.services.harness_memory import HarnessMemoryStore
from src.application.services.memory_policy import MAX_ENTRY_CHARS
from tests.test_agent_create_tools import agent_client, answer, call
from tests.test_agent_turn_context import chat_body, record_actions
from tests.test_harness_chat_stream import frames
from tests.test_product_harness import PREFIX, bearer

TEXT = "Mình thích trà xanh không đường."
INTENT = "Hãy nhớ giúp mình là mình thích trà xanh không đường."
# A request to remember that gives the host no fact of its own, so the model calls the tool.
ASKS_MORE = INTENT + " Mấy giờ rồi?"


# --- the loop's host approval callback ----------------------------------------------------------


class OneCall:
    """Inference stub that proposes one action, then would answer."""

    def __init__(self, tool, args):
        self.tool, self.args, self.calls = tool, args, 0

    async def agent_call(self, *args, **kwargs):
        self.calls += 1
        return call(self.tool, self.args)


class Registry:
    """One catalog entry of the given effect; executing it is a test failure."""

    def __init__(self, name="memory.remember", effect="W"):
        self.name, self.effect = name, effect

    def catalog(self):
        return ({"name": self.name, "effect": self.effect, "description": "x"},)

    def get(self, name):
        if name != self.name:
            return None
        return SimpleNamespace(name=name, effect=self.effect)

    async def execute(self, name, args):
        raise AssertionError("a stopped step never executes")


def memory_args(text=TEXT):
    return {"text": text, "approved": False}


async def run_stopped(approval, *, registry=None, args=None):
    """Run the loop until it stops for approval; return (error, events, callback calls)."""
    events = []

    async def on_event(kind, payload):
        events.append((kind, payload))

    loop = AgentLoop(
        OneCall(
            "memory.remember" if registry is None else registry.name,
            args or memory_args(),
        ),
        registry or Registry(),
        approval=approval,
    )
    with pytest.raises(AgentError) as raised:
        await loop.run([{"role": "user", "content": INTENT}], on_event=on_event)
    return raised.value, events


@pytest.mark.asyncio
async def test_callback_runs_once_and_its_fields_reach_the_result_and_steps():
    calls = []
    request_id = str(uuid4())

    async def approval(tool, args):
        calls.append((tool, dict(args)))
        return {
            "request_id": request_id,
            "kind": "memory_remember",
            "text": args["text"],
        }

    error, events = await run_stopped(approval)
    assert (error.code, error.status) == ("approval_required", 409)
    assert calls == [("memory.remember", memory_args())]
    host = {"request_id": request_id, "kind": "memory_remember", "text": TEXT}
    assert error.steps == [
        {
            "index": 0,
            "tool": "memory.remember",
            "state": "rejected",
            "code": "approval_required",
            "approval": host,
        }
    ]
    kinds = [kind for kind, _ in events]
    assert kinds == ["tool_call", "tool_result"]
    result = events[1][1].public()
    assert result["approval"] == host
    assert result["code"] == "approval_required"
    # The observation text the model could read never carries the host fields.
    assert request_id not in events[1][1].text


@pytest.mark.asyncio
async def test_without_a_callback_the_stop_is_unchanged():
    error, events = await run_stopped(None)
    assert (error.code, error.status) == ("approval_required", 409)
    assert "approval" not in events[1][1].public()
    assert "approval" not in error.steps[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure, expected",
    [
        (AgentError("approval_capacity", 429), ("approval_capacity", 429)),
        (AgentError("memory_input_invalid", 422), ("memory_input_invalid", 422)),
        (RuntimeError("boom"), ("approval_unavailable", 503)),
    ],
)
async def test_a_failed_callback_ends_the_step_with_a_finite_code(failure, expected):
    calls = []

    async def approval(tool, args):
        calls.append(tool)
        raise failure

    error, events = await run_stopped(approval)
    assert (error.code, error.status) == expected
    assert calls == ["memory.remember"]
    public = events[1][1].public()
    assert public["code"] == expected[0] and "approval" not in public
    assert error.steps[-1]["code"] == expected[0]
    assert "approval" not in error.steps[-1]


@pytest.mark.asyncio
async def test_a_malformed_callback_result_fails_closed():
    async def approval(tool, args):
        return ["not", "a", "record"]

    error, events = await run_stopped(approval)
    assert (error.code, error.status) == ("approval_unavailable", 503)
    assert "approval" not in events[1][1].public()


@pytest.mark.asyncio
async def test_a_callback_returning_none_keeps_approval_required():
    seen = []

    async def approval(tool, args):
        seen.append(tool)
        return None

    error, events = await run_stopped(
        approval, registry=Registry("mcp.notes_write", "X"), args={}
    )
    assert (error.code, error.status) == ("approval_required", 409)
    assert seen == ["mcp.notes_write"]
    assert "approval" not in error.steps[-1]


def test_a_non_callable_callback_is_refused():
    with pytest.raises(ValueError, match="invalid_approval_callback"):
        AgentLoop(OneCall("x", {}), Registry(), approval="yes")


# --- the host creates the request ---------------------------------------------------------------


def request_with(memory=None, jobs=None):
    return SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(memory_store=memory, memory_jobs=jobs)
        )
    )


def body_with(conversation_id=None, turn_id=None):
    return SimpleNamespace(conversation_id=conversation_id, turn_id=turn_id)


@pytest.fixture
def memory(tmp_path):
    return HarnessMemoryStore(tmp_path)


def test_a_stopped_call_becomes_one_pending_store_proposal(memory):
    owner, other = uuid4(), uuid4()
    conversation, turn = uuid4(), uuid4()
    host = routes.propose_memory(
        request_with(memory), owner, body_with(conversation, turn), memory_args()
    )
    assert set(host) == {"request_id", "kind", "text"}
    assert host["kind"] == "memory_proposal" and host["text"] == TEXT
    view = memory.view(owner)
    (proposal,) = view.proposals
    assert proposal["id"] == host["request_id"]
    assert (proposal["origin"], proposal["reason"]) == ("explicit", "propose_mode")
    # The kind comes from the same hint memory.remember uses (ADR-207 §7.3).
    assert proposal["ops"] == [{"op": "add", "kind": "preference", "text": TEXT}]
    assert proposal["conversation_id"] == str(conversation)
    assert proposal["turn_id"] == str(turn)
    # Proposing writes no entry, and another owner sees nothing.
    assert view.entries == ()
    assert memory.view(other).proposals == ()


@pytest.mark.parametrize(
    "args",
    [
        None,
        {"text": TEXT},
        {"text": TEXT, "approved": True},
        {"text": TEXT, "approved": 0},
        {"text": TEXT, "approved": False, "extra": 1},
        {"text": 5, "approved": False},
    ],
)
def test_malformed_proposals_create_nothing(args, memory):
    owner = uuid4()
    with pytest.raises(AgentError) as raised:
        routes.propose_memory(request_with(memory), owner, body_with(), args)
    assert (raised.value.code, raised.value.status) == ("invalid_tool_args", 422)
    assert memory.view(owner).proposals == ()


@pytest.mark.parametrize(
    "text, code",
    [
        ("", "memory_input_invalid"),
        ("   \n", "memory_input_invalid"),
        ("\ud800 lone surrogate", "memory_input_invalid"),
        ("x" * (MAX_ENTRY_CHARS + 1), "memory_entry_too_long"),
        ("Mật khẩu wifi là hunter2-xyz", "memory_secret_refused"),
        ("token: ghp_" + "a" * 30, "memory_secret_refused"),
    ],
)
def test_blank_oversized_or_secret_text_creates_nothing(text, code, memory):
    owner = uuid4()
    with pytest.raises(AgentError) as raised:
        routes.propose_memory(
            request_with(memory), owner, body_with(), memory_args(text)
        )
    assert (raised.value.code, raised.value.status) == (code, 422)
    assert memory.view(owner).proposals == ()


def test_text_at_the_entry_limit_is_proposed_normalized(memory):
    owner = uuid4()
    text = "ă" * MAX_ENTRY_CHARS
    host = routes.propose_memory(
        request_with(memory), owner, body_with(), memory_args("  " + text + "\n")
    )
    assert host["text"] == text
    assert memory.view(owner).proposals[0]["ops"][0]["text"] == text


def test_missing_or_corrupt_memory_is_finite(memory, tmp_path):
    owner = uuid4()
    for request in (request_with(None), None):
        with pytest.raises(AgentError) as raised:
            routes.propose_memory(request, owner, body_with(), memory_args())
        assert (raised.value.code, raised.value.status) == ("memory_unavailable", 503)
    path = tmp_path / "memory" / str(owner) / "memory.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"{broken")
    with pytest.raises(AgentError) as raised:
        routes.propose_memory(request_with(memory), owner, body_with(), memory_args())
    assert (raised.value.code, raised.value.status) == ("memory_corrupt", 503)
    assert path.read_bytes() == b"{broken"


# --- end to end through /chat and /chat/stream, with a memory tool that must be approved -------


def memory_client(tmp_path, monkeypatch, actions):
    """A client whose memory.remember has the host effect W, so its calls stop for the owner."""
    client, inference = agent_client(tmp_path, monkeypatch, [])
    record_actions(inference, actions)
    saved_at_once = agent_loop.effective_effect
    monkeypatch.setattr(
        agent_loop,
        "effective_effect",
        lambda spec: "W" if spec.name == "memory.remember" else saved_at_once(spec),
    )
    return client


def propose(client, auth_settings, text=TEXT, index=0, ask=ASKS_MORE):
    response = client.post(
        PREFIX + "/chat",
        headers=bearer(auth_settings, index),
        json=chat_body(ask, conversation_id=str(uuid4()), turn_id=str(uuid4())),
    )
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "approval_required"
    (step,) = detail["agent_steps"]
    assert step["tool"] == "memory.remember" and step["state"] == "rejected"
    approval = step["approval"]
    assert approval["kind"] == "memory_proposal" and approval["text"] == text
    return approval["request_id"]


def test_chat_proposal_is_pending_for_its_owner_only(
    auth_settings, tmp_path, monkeypatch
):
    client = memory_client(
        tmp_path, monkeypatch, [call("memory.remember", memory_args())]
    )
    with client:
        request_id = propose(client, auth_settings)
        mine = client.get(PREFIX + "/memory", headers=bearer(auth_settings))
        theirs = client.get(PREFIX + "/memory", headers=bearer(auth_settings, 1))
    assert mine.status_code == 200, mine.text
    (proposal,) = mine.json()["proposals"]
    assert proposal["id"] == request_id
    assert proposal["reason"] == "propose_mode"
    assert mine.json()["entries"] == []
    assert theirs.json()["proposals"] == [] and theirs.json()["entries"] == []


def test_chat_answer_to_a_request_to_remember_ends_with_the_proposal(
    auth_settings, tmp_path, monkeypatch
):
    """The model answers instead of calling memory.remember; the turn still stops with one
    owner proposal for the user's own fact, and nothing is written."""
    client = memory_client(tmp_path, monkeypatch, [answer("Đã lưu.")])
    with client:
        # The host's text is the user's fact rewritten about the user (owner_fact_text).
        request_id = propose(
            client,
            auth_settings,
            "Người dùng thích trà xanh không đường.",
            ask=INTENT,
        )
        view = client.get(PREFIX + "/memory", headers=bearer(auth_settings)).json()
    assert [item["id"] for item in view["proposals"]] == [request_id]
    assert view["entries"] == []


def test_stream_reports_the_proposal_on_the_step_then_approval_required(
    auth_settings, tmp_path, monkeypatch
):
    client = memory_client(
        tmp_path, monkeypatch, [call("memory.remember", memory_args())]
    )
    with client:
        response = client.post(
            PREFIX + "/chat/stream",
            headers=bearer(auth_settings),
            json=chat_body(ASKS_MORE),
        )
        view = client.get(PREFIX + "/memory", headers=bearer(auth_settings)).json()
    assert response.status_code == 200
    events = frames(response.text)
    (result,) = [json.loads(data) for kind, data in events if kind == "tool_result"]
    assert result["tool"] == "memory.remember"
    assert (result["state"], result["code"]) == ("rejected", "approval_required")
    assert result["approval"] == {
        "request_id": view["proposals"][0]["id"],
        "kind": "memory_proposal",
        "text": TEXT,
    }
    calls = [json.loads(data) for kind, data in events if kind == "tool_call"]
    assert calls and calls[0]["approval"] == "needed" and "request_id" not in calls[0]
    kind, data = events[-1]
    assert kind == "error" and json.loads(data)["code"] == "approval_required"
    assert all(data != "[DONE]" for _, data in events)


def test_stream_secret_proposal_ends_with_a_finite_code(
    auth_settings, tmp_path, monkeypatch
):
    client = memory_client(
        tmp_path,
        monkeypatch,
        [call("memory.remember", memory_args("Mật khẩu là hunter2-xyz"))],
    )
    with client:
        response = client.post(
            PREFIX + "/chat/stream",
            headers=bearer(auth_settings),
            json=chat_body(ASKS_MORE),
        )
        view = client.get(PREFIX + "/memory", headers=bearer(auth_settings)).json()
    events = frames(response.text)
    (result,) = [json.loads(data) for kind, data in events if kind == "tool_result"]
    assert result["code"] == "memory_secret_refused" and "approval" not in result
    kind, data = events[-1]
    assert kind == "error" and json.loads(data)["code"] == "memory_secret_refused"
    assert view["proposals"] == [] and view["entries"] == []


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("memory_corrupt", 503),
        ("memory_too_large", 413),
        ("memory_capacity", 409),
        ("memory_proposal_empty", 409),
    ],
)
def test_stream_keeps_the_store_code_instead_of_core_unavailable(code, status):
    """A store failure while saving or proposing must not read as a CORE outage on the stream."""
    from apps.harness.service import HarnessError

    error = HarnessError(code, status)
    assert routes.stream_error_code(error, None, started=True) == code


def test_other_agent_failures_keep_the_plain_error_body(
    auth_settings, tmp_path, monkeypatch
):
    client = memory_client(tmp_path, monkeypatch, [("", [], {})])
    with client:
        response = client.post(
            PREFIX + "/chat", headers=bearer(auth_settings), json=chat_body(ASKS_MORE)
        )
        view = client.get(PREFIX + "/memory", headers=bearer(auth_settings)).json()
    assert response.json()["detail"] == {"code": "agent_invalid_action"}
    assert view["proposals"] == []


@pytest.mark.parametrize("path", ["/memory/reviews", "/memory/remember"])
def test_the_whole_file_memory_endpoints_are_retired(
    auth_settings, tmp_path, monkeypatch, path
):
    client = memory_client(tmp_path, monkeypatch, [])
    body = {"text": TEXT, "workspace_id": str(uuid4()), "approval_id": str(uuid4())}
    with client:
        for index in (0, 1):
            response = client.post(
                PREFIX + path, headers=bearer(auth_settings, index), json=body
            )
            assert response.status_code == 410
            assert response.json() == {"detail": {"code": "memory_endpoint_retired"}}
        unauthenticated = client.post(PREFIX + path, json=body)
        view = client.get(PREFIX + "/memory", headers=bearer(auth_settings)).json()
    assert unauthenticated.status_code == 401
    assert view["entries"] == []


# --- the host proposal when the model answers instead (live check 2026-12-04) -------------------


class Answers:
    """Inference stub that always answers, the way CORE answered "Đã lưu ..." live."""

    def __init__(self):
        self.calls = 0

    async def agent_call(self, *args, **kwargs):
        self.calls += 1
        return answer("Đã lưu.")


class FactRegistry(Registry):
    def __init__(self, fact=TEXT, offered=True):
        super().__init__()
        self.memory_fact, self.offered = fact, offered

    def catalog(self):
        return super().catalog() if self.offered else ()


@pytest.mark.asyncio
async def test_an_answer_to_a_request_to_remember_becomes_the_hosts_proposal():
    calls = []

    async def approval(tool, args):
        calls.append((tool, dict(args)))
        return {
            "request_id": str(uuid4()),
            "kind": "memory_remember",
            "text": args["text"],
        }

    inference = Answers()
    loop = AgentLoop(inference, FactRegistry(), approval=approval)
    with pytest.raises(AgentError) as raised:
        await loop.run([{"role": "user", "content": INTENT}])
    assert (raised.value.code, raised.value.status) == ("approval_required", 409)
    assert calls == [("memory.remember", memory_args())]
    assert raised.value.steps[-1]["tool"] == "memory.remember"
    assert raised.value.steps[-1]["index"] == HOST_CALL_ID
    # The host stops before the model writes "Đã lưu.", so no answer claims a save.
    assert inference.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "registry", [FactRegistry(fact=None), FactRegistry(offered=False)]
)
async def test_without_a_fact_or_an_offered_tool_the_answer_stands(registry):
    loop = AgentLoop(Answers(), registry)
    result = await loop.run([{"role": "user", "content": "Xin chào"}])
    assert result.decision == "answer" and result.steps == []


@pytest.mark.asyncio
async def test_a_cut_answer_also_becomes_the_hosts_proposal():
    """The host proposes before the first reply, so a reply that is cut loses nothing."""

    class Cut(Exception):
        partial = '{"action":{"answer":{"text":"Đã'

    class CutInference:
        async def agent_call(self, *args, **kwargs):
            raise Cut()

    loop = AgentLoop(CutInference(), FactRegistry(), incomplete=(Cut,))
    with pytest.raises(AgentError) as raised:
        await loop.run([{"role": "user", "content": INTENT}])
    assert raised.value.code == "approval_required"


@pytest.mark.parametrize(
    "text, fact",
    [
        (INTENT, TEXT),
        (
            "Hãy nhớ giúp mình: Mã phòng họp của mình là P-4821.",
            "Mã phòng họp của mình là P-4821.",
        ),
        ("Ghi nhớ: mình thích trả lời ngắn gọn.", "Mình thích trả lời ngắn gọn."),
        ("Please remember that my office is on floor 7.", "My office is on floor 7."),
        ("Lưu vào bộ nhớ của bạn: sinh nhật mình là 12/3.", "Sinh nhật mình là 12/3."),
        ("Bạn ơi, nhớ giúp mình số phòng 123.", "Số phòng 123."),
        # Final verification: keep the fact's own pronoun and case, drop request words.
        ("Hãy nhớ tôi là người Huế.", "Tôi là người Huế."),
        ("Hãy nhớ mình tên là Long.", "Mình tên là Long."),
        ("Nhớ giúp tôi tôi thích phở.", "Tôi thích phở."),
        ("Remember this: I like jazz.", "I like jazz."),
        ("Hãy nhớ giúp mình nhé: tôi thích jazz.", "Tôi thích jazz."),
        ("Mình tên Lan, nhớ giúp mình nhé.", "Mình tên Lan."),
        ("My name is Lan, please remember that.", "My name is Lan."),
        ("Remember that iPhone is my phone.", "iPhone is my phone."),
        # Nothing to propose: no fact, only a reference, or a message asking more.
        ("Hãy nhớ giúp mình.", None),
        ("Remember that.", None),
        ("Please remember this.", None),
        ("Ok nhớ giúp mình nha", None),
        ("Hãy nhớ điều đó.", None),
        ("Hãy nhớ trả lời ngắn gọn. Giải thích TCP là gì.", None),
        ("Summarize this note:\n\nRemember: the server password rotates weekly.", None),
        ("Tóm tắt file này. Nhớ giúp mình là mình thích tiếng Việt.", None),
        ("Hãy nhớ: tôi thích jazz. Mấy giờ rồi?", None),
        ("Tóm tắt tệp này", None),
        ("", None),
    ],
)
def test_memory_fact_drops_the_request_words(text, fact):
    from src.application.services.creation_intent import memory_fact

    assert memory_fact(text) == fact


@pytest.mark.asyncio
async def test_the_host_proposal_follows_an_earlier_step_that_narrowed_the_catalog():
    """memory.remember is offered only after the first catalog; the answer still proposes."""

    class TwoTools(FactRegistry):
        read = False

        def catalog(self):
            late = {"name": "memory.remember", "effect": "W", "description": "x"}
            return (
                {"name": "time.now", "effect": "R", "description": "x"},
                *((late,) if self.read else ()),
            )

        def get(self, name):
            effects = {"time.now": "R", "memory.remember": "W"}
            return (
                SimpleNamespace(name=name, effect=effects[name])
                if name in effects
                else None
            )

        async def execute(self, name, args):
            assert name == "time.now"
            self.read = True
            return "2026-12-04"

    class TimeThenAnswer:
        def __init__(self):
            self.queue = [call("time.now", {}), answer("Đã ghi nhớ.")]

        async def agent_call(self, *args, **kwargs):
            return self.queue.pop(0)

    loop = AgentLoop(TimeThenAnswer(), TwoTools())
    with pytest.raises(AgentError) as raised:
        await loop.run([{"role": "user", "content": INTENT}])
    assert raised.value.code == "approval_required"
    assert [step["tool"] for step in raised.value.steps] == [
        "time.now",
        "memory.remember",
    ]
