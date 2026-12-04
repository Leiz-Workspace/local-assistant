"""ADR-203 §16: a memory.remember proposal in chat creates one owner/text-bound pending approval."""

import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from apps.harness import routes
from src.application.services.agent_loop import AgentError, AgentLoop
from src.application.services.approvals import ApprovalStore
from src.application.services.harness_memory import (
    MAX_MEMORY_BYTES,
    HarnessMemoryStore,
)
from src.application.services.workspace_policy import WorkspaceSpec
from src.infrastructure.readonly_workspace import WorkspaceCatalog
from tests.test_agent_create_tools import agent_client, answer, call
from tests.test_agent_turn_context import chat_body, record_actions
from tests.test_harness_chat_stream import frames
from tests.test_product_harness import PREFIX, bearer

TEXT = "Mình thích trà xanh không đường."
SECOND = "Mình ở Huế."
INTENT = "Hãy nhớ giúp mình là mình thích trà xanh không đường."


# --- the loop's host approval callback ----------------------------------------------------------


class OneCall:
    """Inference stub that proposes one action, then would answer."""

    def __init__(self, tool, args):
        self.tool, self.args, self.calls = tool, args, 0

    async def action(self, *args, **kwargs):
        self.calls += 1
        return {"action": {"call": {"tool": self.tool, "args": self.args}}}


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


async def run_stopped(approval, *, registry=None, args=None, mode="auto"):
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
        mode=mode,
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
        approval, registry=Registry("time.now", "R"), args={}, mode="propose"
    )
    assert (error.code, error.status) == ("approval_required", 409)
    assert seen == ["time.now"]
    assert "approval" not in error.steps[-1]


def test_a_non_callable_callback_is_refused():
    with pytest.raises(ValueError, match="invalid_approval_callback"):
        AgentLoop(OneCall("x", {}), Registry(), approval="yes")


# --- the host creates the request ---------------------------------------------------------------


def catalog_for(*pairs):
    return WorkspaceCatalog(
        [
            WorkspaceSpec(owner, workspace, f"/srv/ws-{index}", f"ws-{index}")
            for index, (owner, workspace) in enumerate(pairs)
        ]
    )


def request_with(store, memory=None):
    return SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(approval_store=store, memory_store=memory)
        )
    )


@pytest.fixture
def memory(tmp_path):
    return HarnessMemoryStore(tmp_path)


def test_the_owners_first_workspace_in_catalog_order_binds_the_request(memory):
    owner, other = uuid4(), uuid4()
    first, second, foreign = uuid4(), uuid4(), uuid4()
    store = ApprovalStore(
        catalog_for((other, foreign), (owner, first), (owner, second))
    )
    assert routes.memory_approval_workspace(store, owner) == first
    assert routes.memory_approval_workspace(store, uuid4()) is None
    host = routes.propose_memory_approval(
        request_with(store, memory), owner, memory_args()
    )
    assert set(host) == {"request_id", "kind", "text", "content"}
    assert host["kind"] == "memory_remember" and host["text"] == TEXT
    # Empty memory: the whole memory to write is the fact itself.
    assert host["content"] == TEXT
    review = store.review(owner, UUID(host["request_id"]))
    assert review["workspace_id"] == str(first)
    assert review["artifact"] == TEXT
    assert review["state"] == "pending"
    assert len(store.list(owner)) == 1
    assert store.list(other) == []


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
    store = ApprovalStore(catalog_for((owner, uuid4())))
    with pytest.raises(AgentError) as raised:
        routes.propose_memory_approval(request_with(store, memory), owner, args)
    assert (raised.value.code, raised.value.status) == ("invalid_tool_args", 422)
    assert store.list(owner) == []


@pytest.mark.parametrize(
    "text", ["", "   \n", "x" * (MAX_MEMORY_BYTES + 1), "\ud800 lone surrogate"]
)
def test_blank_oversized_or_unencodable_text_creates_nothing(text, memory):
    owner = uuid4()
    store = ApprovalStore(catalog_for((owner, uuid4())))
    with pytest.raises(AgentError) as raised:
        routes.propose_memory_approval(
            request_with(store, memory), owner, memory_args(text)
        )
    assert (raised.value.code, raised.value.status) == ("memory_input_invalid", 422)
    assert store.list(owner) == []


def test_text_at_the_memory_limit_is_accepted(memory):
    owner = uuid4()
    store = ApprovalStore(catalog_for((owner, uuid4())))
    text = "ă" * (MAX_MEMORY_BYTES // 2)
    host = routes.propose_memory_approval(
        request_with(store, memory), owner, memory_args(text)
    )
    assert store.review(owner, UUID(host["request_id"]))["artifact"] == text


@pytest.mark.parametrize(
    "base, expected",
    [
        (SECOND, f"{SECOND}\n{TEXT}"),
        (f"{SECOND}\n", f"{SECOND}\n{TEXT}"),
        (f"{SECOND}\n\n", f"{SECOND}\n\n{TEXT}"),
    ],
)
def test_the_request_is_bound_to_current_memory_plus_the_fact(memory, base, expected):
    owner = uuid4()
    store = ApprovalStore(catalog_for((owner, uuid4())))
    memory.remember(owner, base, approved=True)
    host = routes.propose_memory_approval(
        request_with(store, memory), owner, memory_args()
    )
    assert host["text"] == TEXT and host["content"] == expected
    review = store.review(owner, UUID(host["request_id"]))
    assert review["artifact"] == expected
    # Proposing writes nothing.
    assert memory.load(owner) == base


def test_a_merge_over_the_memory_limit_creates_nothing(memory):
    owner = uuid4()
    store = ApprovalStore(catalog_for((owner, uuid4())))
    memory.remember(owner, "x" * (MAX_MEMORY_BYTES - len(TEXT.encode())), approved=True)
    with pytest.raises(AgentError) as raised:
        routes.propose_memory_approval(
            request_with(store, memory), owner, memory_args()
        )
    assert (raised.value.code, raised.value.status) == ("memory_too_large", 413)
    assert store.list(owner) == []
    # One byte less leaves room for the separator line break.
    memory.remember(
        owner, "x" * (MAX_MEMORY_BYTES - len(TEXT.encode()) - 1), approved=True
    )
    host = routes.propose_memory_approval(
        request_with(store, memory), owner, memory_args()
    )
    assert len(host["content"].encode()) == MAX_MEMORY_BYTES


def test_missing_or_unreadable_memory_creates_nothing(memory, tmp_path):
    owner = uuid4()
    store = ApprovalStore(catalog_for((owner, uuid4())))
    with pytest.raises(AgentError) as raised:
        routes.propose_memory_approval(request_with(store, None), owner, memory_args())
    assert (raised.value.code, raised.value.status) == ("memory_unavailable", 503)
    (tmp_path / "memory" / f"{owner}.md").parent.mkdir(exist_ok=True)
    (tmp_path / "memory" / f"{owner}.md").write_bytes(b"x" * (MAX_MEMORY_BYTES + 1))
    with pytest.raises(AgentError) as raised:
        routes.propose_memory_approval(
            request_with(store, memory), owner, memory_args()
        )
    assert (raised.value.code, raised.value.status) == ("memory_too_large", 413)
    assert store.list(owner) == []


def test_the_host_base_records_are_bounded_and_expire(memory, monkeypatch):
    owner = uuid4()
    store = ApprovalStore(catalog_for((owner, uuid4())))
    request = request_with(store, memory)
    now = [5000.0]
    monkeypatch.setattr(routes, "memory_clock", lambda: now[0])
    monkeypatch.setattr(routes, "MAX_MEMORY_BASES", 2)
    first = routes.propose_memory_approval(request, owner, memory_args())
    routes.propose_memory_approval(request, owner, memory_args())
    with pytest.raises(AgentError) as raised:
        routes.propose_memory_approval(request, owner, memory_args())
    assert (raised.value.code, raised.value.status) == ("approval_capacity", 429)
    assert len(store.list(owner)) == 2
    assert routes.memory_base(request.app, first["request_id"], owner) is not None
    # Another owner never sees this owner's base.
    assert routes.memory_base(request.app, first["request_id"], uuid4()) is None
    # Records outlive the approval's own 300 s lifetime, then are dropped.
    now[0] += routes.MEMORY_BASE_SECONDS - 1
    assert routes.memory_base(request.app, first["request_id"], owner) is not None
    now[0] += 2
    assert routes.memory_base(request.app, first["request_id"], owner) is None
    assert routes.MEMORY_BASE_SECONDS > 300
    routes.propose_memory_approval(request, owner, memory_args())


def test_missing_store_or_workspace_and_capacity_are_finite(memory):
    owner = uuid4()
    with pytest.raises(AgentError) as raised:
        routes.propose_memory_approval(request_with(None), owner, memory_args())
    assert (raised.value.code, raised.value.status) == ("approval_unavailable", 503)
    with pytest.raises(AgentError) as raised:
        routes.propose_memory_approval(None, owner, memory_args())
    assert raised.value.code == "approval_unavailable"
    store = ApprovalStore(catalog_for((uuid4(), uuid4())))
    with pytest.raises(AgentError) as raised:
        routes.propose_memory_approval(
            request_with(store, memory), owner, memory_args()
        )
    assert (raised.value.code, raised.value.status) == (
        "approval_workspace_not_found",
        404,
    )
    full = ApprovalStore(catalog_for((owner, uuid4())))
    request = request_with(full, memory)
    for _ in range(64):
        routes.propose_memory_approval(request, owner, memory_args())
    with pytest.raises(AgentError) as raised:
        routes.propose_memory_approval(request, owner, memory_args())
    assert (raised.value.code, raised.value.status) == ("approval_capacity", 429)


# --- end to end through /chat, /approvals and /memory/remember -----------------------------------


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def memory_client(tmp_path, monkeypatch, auth_settings, actions):
    client, inference = agent_client(tmp_path, monkeypatch, [], documents=False)
    record_actions(inference, actions)
    owner, other = auth_settings["principals"]
    workspaces = {owner: uuid4(), other: uuid4()}
    clock = Clock()
    store = ApprovalStore(
        catalog_for((owner, workspaces[owner]), (other, workspaces[other])), clock=clock
    )
    return client, store, workspaces, clock


def propose(client, auth_settings, store, text=TEXT, content=None):
    client.app.state.approval_store = store
    response = client.post(
        PREFIX + "/chat", headers=bearer(auth_settings), json=chat_body(INTENT)
    )
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "approval_required"
    (step,) = detail["agent_steps"]
    assert step["tool"] == "memory.remember" and step["state"] == "rejected"
    approval = step["approval"]
    assert approval["kind"] == "memory_remember" and approval["text"] == text
    assert approval["content"] == (text if content is None else content)
    return approval["request_id"]


def approve(client, auth_settings, request_id, index=0):
    review = client.get(
        PREFIX + f"/approvals/{request_id}", headers=bearer(auth_settings, index)
    )
    assert review.status_code == 200, review.text
    body = review.json()
    decided = client.post(
        PREFIX + f"/approvals/{request_id}/decision",
        headers=bearer(auth_settings, index),
        json={
            "decision": "approve",
            "scope_digest": body["scope_digest"],
            "review_nonce": body["review_nonce"],
        },
    )
    assert decided.status_code == 200, decided.text
    return body


def remember(client, auth_settings, request_id, text, workspace, index=0):
    return client.post(
        PREFIX + "/memory/remember",
        headers=bearer(auth_settings, index),
        json={"approval_id": request_id, "text": text, "workspace_id": str(workspace)},
    )


def test_chat_proposal_creates_exactly_one_request_and_the_owner_saves_it(
    auth_settings, tmp_path, monkeypatch
):
    owner, other = auth_settings["principals"]
    client, store, workspaces, _ = memory_client(
        tmp_path, monkeypatch, auth_settings, [call("memory.remember", memory_args())]
    )
    with client:
        request_id = propose(client, auth_settings, store)
        rows = store.list(owner)
        assert [row["request_id"] for row in rows] == [request_id]
        assert rows[0]["kind"] == "memory_remember"
        assert store.list(other) == []
        # The chat turn wrote nothing.
        assert client.app.state.memory_store.load(owner) == ""
        review = approve(client, auth_settings, request_id)
        assert review["artifact"] == TEXT
        assert review["workspace_id"] == str(workspaces[owner])
        saved = remember(client, auth_settings, request_id, TEXT, workspaces[owner])
        assert saved.status_code == 200, saved.text
        assert saved.json()["status"] == "memory_saved"
        assert client.app.state.memory_store.load(owner) == TEXT
        # Replay: the one-time grant is spent.
        again = remember(client, auth_settings, request_id, TEXT, workspaces[owner])
        assert again.status_code == 409
        assert again.json()["detail"]["code"] == "approval_state_conflict"


def test_another_owner_cannot_review_decide_or_consume(
    auth_settings, tmp_path, monkeypatch
):
    owner, other = auth_settings["principals"]
    client, store, workspaces, _ = memory_client(
        tmp_path, monkeypatch, auth_settings, [call("memory.remember", memory_args())]
    )
    with client:
        request_id = propose(client, auth_settings, store)
        foreign = client.get(
            PREFIX + f"/approvals/{request_id}", headers=bearer(auth_settings, 1)
        )
        assert foreign.status_code == 404
        review = store.review(owner, UUID(request_id))
        decided = client.post(
            PREFIX + f"/approvals/{request_id}/decision",
            headers=bearer(auth_settings, 1),
            json={
                "decision": "approve",
                "scope_digest": review["scope_digest"],
                "review_nonce": review["review_nonce"],
            },
        )
        assert decided.status_code == 404
        approve(client, auth_settings, request_id)
        for workspace in (workspaces[other], workspaces[owner]):
            stolen = remember(client, auth_settings, request_id, TEXT, workspace, 1)
            assert stolen.status_code == 404
            assert stolen.json()["detail"]["code"] == "approval_not_found"
        assert client.app.state.memory_store.load(other) == ""
        # The grant still belongs to its owner and still works for the exact text.
        saved = remember(client, auth_settings, request_id, TEXT, workspaces[owner])
        assert saved.status_code == 200, saved.text


def test_different_text_or_workspace_cannot_consume_and_invalidates_the_grant(
    auth_settings, tmp_path, monkeypatch
):
    owner, _ = auth_settings["principals"]
    client, store, workspaces, _ = memory_client(
        tmp_path, monkeypatch, auth_settings, [call("memory.remember", memory_args())]
    )
    with client:
        request_id = propose(client, auth_settings, store)
        approve(client, auth_settings, request_id)
        changed = remember(
            client, auth_settings, request_id, TEXT + " Và cà phê.", workspaces[owner]
        )
        assert changed.status_code == 409
        assert changed.json()["detail"]["code"] == "approval_scope_changed"
        # A mismatch invalidates rather than widens: the exact text is refused afterwards.
        exact = remember(client, auth_settings, request_id, TEXT, workspaces[owner])
        assert exact.status_code == 409
        assert exact.json()["detail"]["code"] == "approval_state_conflict"
        assert client.app.state.memory_store.load(owner) == ""


def test_wrong_workspace_cannot_consume(auth_settings, tmp_path, monkeypatch):
    owner, _ = auth_settings["principals"]
    client, store, _, _ = memory_client(
        tmp_path, monkeypatch, auth_settings, [call("memory.remember", memory_args())]
    )
    with client:
        request_id = propose(client, auth_settings, store)
        approve(client, auth_settings, request_id)
        wrong = remember(client, auth_settings, request_id, TEXT, uuid4())
        assert wrong.status_code == 409
        assert wrong.json()["detail"]["code"] == "approval_scope_changed"
        assert client.app.state.memory_store.load(owner) == ""


def test_an_unapproved_or_rejected_request_cannot_be_consumed(
    auth_settings, tmp_path, monkeypatch
):
    owner, _ = auth_settings["principals"]
    client, store, workspaces, _ = memory_client(
        tmp_path, monkeypatch, auth_settings, [call("memory.remember", memory_args())]
    )
    with client:
        request_id = propose(client, auth_settings, store)
        pending = remember(client, auth_settings, request_id, TEXT, workspaces[owner])
        assert pending.status_code == 409
        assert pending.json()["detail"]["code"] == "approval_state_conflict"
        review = client.get(
            PREFIX + f"/approvals/{request_id}", headers=bearer(auth_settings)
        ).json()
        rejected = client.post(
            PREFIX + f"/approvals/{request_id}/decision",
            headers=bearer(auth_settings),
            json={
                "decision": "reject",
                "scope_digest": review["scope_digest"],
                "review_nonce": review["review_nonce"],
            },
        )
        assert rejected.status_code == 200
        assert rejected.json()["state"] == "rejected"
        after = remember(client, auth_settings, request_id, TEXT, workspaces[owner])
        assert after.status_code == 409
        assert client.app.state.memory_store.load(owner) == ""


def test_expired_requests_cannot_be_decided_or_consumed(
    auth_settings, tmp_path, monkeypatch
):
    owner, _ = auth_settings["principals"]
    client, store, workspaces, clock = memory_client(
        tmp_path,
        monkeypatch,
        auth_settings,
        [
            call("memory.remember", memory_args()),
            call("memory.remember", memory_args()),
        ],
    )
    with client:
        # Expired before the decision.
        first = propose(client, auth_settings, store)
        review = client.get(
            PREFIX + f"/approvals/{first}", headers=bearer(auth_settings)
        ).json()
        clock.now += 301
        late = client.post(
            PREFIX + f"/approvals/{first}/decision",
            headers=bearer(auth_settings),
            json={
                "decision": "approve",
                "scope_digest": review["scope_digest"],
                "review_nonce": review["review_nonce"],
            },
        )
        assert late.status_code == 409
        assert late.json()["detail"]["code"] == "approval_state_conflict"
        # Expired after the decision, before consumption.
        second = propose(client, auth_settings, store)
        approve(client, auth_settings, second)
        clock.now += 301
        expired = remember(client, auth_settings, second, TEXT, workspaces[owner])
        assert expired.status_code == 409
        assert expired.json()["detail"]["code"] == "approval_state_conflict"
        assert client.app.state.memory_store.load(owner) == ""


def test_two_facts_saved_from_chat_are_both_kept(auth_settings, tmp_path, monkeypatch):
    owner, _ = auth_settings["principals"]
    client, store, workspaces, _ = memory_client(
        tmp_path,
        monkeypatch,
        auth_settings,
        [
            call("memory.remember", memory_args()),
            call("memory.remember", memory_args(SECOND)),
            call("memory.remember", memory_args(SECOND)),
        ],
    )
    with client:
        first = propose(client, auth_settings, store)
        approve(client, auth_settings, first)
        saved = remember(client, auth_settings, first, TEXT, workspaces[owner])
        assert saved.status_code == 200, saved.text
        merged = f"{TEXT}\n{SECOND}"
        second = propose(client, auth_settings, store, SECOND, merged)
        review = approve(client, auth_settings, second)
        assert review["artifact"] == merged
        # Only the reviewed whole content consumes the grant, never the new line alone.
        alone = remember(client, auth_settings, second, SECOND, workspaces[owner])
        assert alone.status_code == 409
        assert alone.json()["detail"]["code"] == "approval_scope_changed"
        assert client.app.state.memory_store.load(owner) == TEXT
        third = propose(client, auth_settings, store, SECOND, merged)
        approve(client, auth_settings, third)
        saved = remember(client, auth_settings, third, merged, workspaces[owner])
        assert saved.status_code == 200, saved.text
        assert client.app.state.memory_store.load(owner) == merged
        assert routes.memory_base(client.app, third, owner) is None


def test_memory_changed_after_the_proposal_refuses_the_older_request(
    auth_settings, tmp_path, monkeypatch
):
    owner, _ = auth_settings["principals"]
    client, store, workspaces, _ = memory_client(
        tmp_path,
        monkeypatch,
        auth_settings,
        [
            call("memory.remember", memory_args()),
            call("memory.remember", memory_args(SECOND)),
        ],
    )
    with client:
        # Both proposed against empty memory, before either is saved.
        first = propose(client, auth_settings, store)
        second = propose(client, auth_settings, store, SECOND)
        approve(client, auth_settings, first)
        approve(client, auth_settings, second)
        saved = remember(client, auth_settings, first, TEXT, workspaces[owner])
        assert saved.status_code == 200, saved.text
        stale = remember(client, auth_settings, second, SECOND, workspaces[owner])
        assert stale.status_code == 409
        assert stale.json()["detail"]["code"] == "memory_changed"
        # The first fact survives; the stale grant was not consumed and cannot be widened.
        assert client.app.state.memory_store.load(owner) == TEXT
        assert store.review(owner, UUID(second))["state"] == "approved"
        foreign = remember(client, auth_settings, second, SECOND, workspaces[owner], 1)
        assert foreign.status_code == 404
        assert client.app.state.memory_store.load(owner) == TEXT


def test_cli_reviews_keep_the_replace_semantics(auth_settings, tmp_path, monkeypatch):
    owner, _ = auth_settings["principals"]
    client, store, workspaces, _ = memory_client(
        tmp_path, monkeypatch, auth_settings, []
    )
    with client:
        client.app.state.approval_store = store
        client.app.state.memory_store.remember(owner, TEXT, approved=True)
        created = client.post(
            PREFIX + "/memory/reviews",
            headers=bearer(auth_settings),
            json={"text": SECOND, "workspace_id": str(workspaces[owner])},
        )
        assert created.status_code == 200, created.text
        request_id = created.json()["request_id"]
        assert routes.memory_base(client.app, request_id, owner) is None
        approve(client, auth_settings, request_id)
        saved = remember(client, auth_settings, request_id, SECOND, workspaces[owner])
        assert saved.status_code == 200, saved.text
        assert client.app.state.memory_store.load(owner) == SECOND


def test_stream_reports_the_pending_request_on_the_step_then_approval_required(
    auth_settings, tmp_path, monkeypatch
):
    owner, _ = auth_settings["principals"]
    client, store, _, _ = memory_client(
        tmp_path, monkeypatch, auth_settings, [call("memory.remember", memory_args())]
    )
    with client:
        client.app.state.approval_store = store
        response = client.post(
            PREFIX + "/chat/stream",
            headers=bearer(auth_settings),
            json=chat_body(INTENT),
        )
        # Read before shutdown: closing the app invalidates every process-local grant.
        rows = store.list(owner)
    assert response.status_code == 200
    events = frames(response.text)
    results = [json.loads(data) for kind, data in events if kind == "tool_result"]
    (result,) = results
    assert result["tool"] == "memory.remember"
    assert (result["state"], result["code"]) == ("rejected", "approval_required")
    assert [row["request_id"] for row in rows] == [result["approval"]["request_id"]]
    assert result["approval"] == {
        "request_id": rows[0]["request_id"],
        "kind": "memory_remember",
        "text": TEXT,
        "content": TEXT,
    }
    calls = [json.loads(data) for kind, data in events if kind == "tool_call"]
    assert calls and calls[0]["approval"] == "needed" and "request_id" not in calls[0]
    kind, data = events[-1]
    assert kind == "error" and json.loads(data)["code"] == "approval_required"
    assert all(data != "[DONE]" for _, data in events)


def test_stream_without_approvals_ends_with_a_finite_code(
    auth_settings, tmp_path, monkeypatch
):
    client, _, _, _ = memory_client(
        tmp_path, monkeypatch, auth_settings, [call("memory.remember", memory_args())]
    )
    with client:
        client.app.state.approval_store = None
        response = client.post(
            PREFIX + "/chat/stream",
            headers=bearer(auth_settings),
            json=chat_body(INTENT),
        )
    events = frames(response.text)
    (result,) = [json.loads(data) for kind, data in events if kind == "tool_result"]
    assert result["code"] == "approval_unavailable" and "approval" not in result
    kind, data = events[-1]
    assert kind == "error" and json.loads(data)["code"] == "approval_unavailable"


def test_other_agent_failures_keep_the_plain_error_body(
    auth_settings, tmp_path, monkeypatch
):
    client, store, _, _ = memory_client(
        tmp_path,
        monkeypatch,
        auth_settings,
        [call("not.a.tool", {})],
    )
    with client:
        client.app.state.approval_store = store
        response = client.post(
            PREFIX + "/chat", headers=bearer(auth_settings), json=chat_body(INTENT)
        )
        assert store.list(auth_settings["principals"][0]) == []
    assert response.json()["detail"] == {"code": "agent_unknown_tool"}


# --- the host proposal when the model answers instead (live check 2026-12-04) -------------------


class Answers:
    """Inference stub that always answers, the way CORE answered "Đã lưu ..." live."""

    def __init__(self):
        self.calls = 0

    async def action(self, *args, **kwargs):
        self.calls += 1
        return {"action": {"answer": {"text": "Đã lưu."}}}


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
    loop = AgentLoop(inference, FactRegistry(), approval=approval, decision_only=True)
    with pytest.raises(AgentError) as raised:
        await loop.run([{"role": "user", "content": INTENT}])
    assert (raised.value.code, raised.value.status) == ("approval_required", 409)
    assert calls == [("memory.remember", memory_args())]
    assert raised.value.steps[-1]["tool"] == "memory.remember"
    assert inference.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "registry", [FactRegistry(fact=None), FactRegistry(offered=False)]
)
async def test_without_a_fact_or_an_offered_tool_the_answer_stands(registry):
    loop = AgentLoop(Answers(), registry, decision_only=True)
    result = await loop.run([{"role": "user", "content": "Xin chào"}])
    assert result.decision == "answer" and result.steps == []


@pytest.mark.asyncio
async def test_a_cut_answer_decision_also_becomes_the_hosts_proposal():
    class Cut(Exception):
        partial = '{"action":{"answer":{"text":"Đã'

    class CutInference:
        async def action(self, *args, **kwargs):
            raise Cut()

    loop = AgentLoop(
        CutInference(), FactRegistry(), decision_only=True, incomplete=(Cut,)
    )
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


def test_chat_answer_to_a_request_to_remember_ends_with_the_proposal(
    auth_settings, tmp_path, monkeypatch
):
    """The model answers instead of calling memory.remember; the turn still stops with one
    owner-bound request for the user's own fact, and nothing is written."""
    owner, _ = auth_settings["principals"]
    client, store, workspaces, _ = memory_client(
        tmp_path, monkeypatch, auth_settings, [answer("Đã lưu.")]
    )
    with client:
        request_id = propose(client, auth_settings, store)
        assert client.app.state.memory_store.load(owner) == ""
        approve(client, auth_settings, request_id)
        saved = remember(client, auth_settings, request_id, TEXT, workspaces[owner])
        assert saved.status_code == 200, saved.text
        assert client.app.state.memory_store.load(owner) == TEXT


@pytest.mark.asyncio
async def test_the_host_proposal_follows_an_earlier_step_that_narrowed_the_catalog():
    """Live: CORE called time.now first; the next step offered nothing, then it answered."""

    class TwoTools(FactRegistry):
        def catalog(self):
            return (
                {"name": "time.now", "effect": "R", "description": "x"},
                {"name": "memory.remember", "effect": "W", "description": "x"},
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
            return "2026-12-04"

    class TimeThenAnswer:
        def __init__(self):
            self.queue = [
                {"action": {"call": {"tool": "time.now", "args": {}}}},
                {"action": {"answer": {"text": "Đã ghi nhớ."}}},
            ]

        async def action(self, *args, catalog=(), **kwargs):
            return self.queue.pop(0)

    loop = AgentLoop(TimeThenAnswer(), TwoTools(), decision_only=True)
    with pytest.raises(AgentError) as raised:
        await loop.run([{"role": "user", "content": INTENT}])
    assert raised.value.code == "approval_required"
    assert [step["tool"] for step in raised.value.steps] == [
        "time.now",
        "memory.remember",
    ]
