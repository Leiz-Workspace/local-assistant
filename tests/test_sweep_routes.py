"""Regression tests for the 2026-12-05 sweep of the harness chat routes.

Covers the agent loop on a profile without tool authority, non-JSON CORE replies under a
history policy, the CORE admission bound on /chat, the evicted-summary deadline, the audit
status of index refusals and an oversized, corrupt or unreadable owner memory document.
"""

import asyncio
import json
import logging
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from apps.api.services.llama_gateway import GatewayError
from apps.harness import routes
from apps.harness.inference import ProductInference
from apps.harness.service import PreemptibleAdmission
from src.application.services.agent_loop import AgentResult
from src.application.services.harness_memory import MAX_FILE_BYTES
from src.application.services.memory_policy import MAX_ENTRY_CHARS
from tests.test_harness_attachments import deployed
from tests.test_harness_chat_stream import MODEL, frames
from tests.test_harness_chat_tools import client_for
from tests.test_product_harness import PREFIX, FixtureInference, bearer

CHAT = PREFIX + "/chat"
STREAM = PREFIX + "/chat/stream"
SUMMARY_POLICY = {"mode": "sliding-window", "evicted_summary": True}


def turn(content="xin chào", **extra):
    """Return a chat body with one user turn."""
    return {"messages": [{"role": "user", "content": content}], **extra}


def code(response):
    """Return the finite error code of a refused request."""
    return response.json()["detail"]["code"]


def hold_admission(client):
    """Take the app's CORE admission lock on its own loop and return the lock."""
    lock = client.app.state.product_harness.admission

    async def hold():
        await lock.acquire(whole=True)

    client.portal.call(hold)
    return lock


# --- [6] the agent loop on a profile without tool authority ---------------------------------


class LoopInference(FixtureInference):
    """The fixture with a model step, which only a service with tool authority may run."""

    async def agent_call(self, messages, **options):
        raise AssertionError("not called")


def loop_service(**changes):
    """A service with every prerequisite of the loop, plus ``changes``."""
    parts = dict(tools_authorized=True, chat_tools=object(), inference=LoopInference())
    return SimpleNamespace(**{**parts, **changes})


@pytest.mark.usefixtures("text_only_unrestricted")
def test_unrestricted_profile_answers_plain_turns_without_the_loop(
    auth_settings, tmp_path, monkeypatch
):
    """The loop needs tool authority, so unrestricted keeps the normal answer path."""
    deployed(monkeypatch, "unrestricted")
    inference = LoopInference()
    with client_for(tmp_path, inference) as client:
        status = client.get(PREFIX + "/status", headers=bearer(auth_settings)).json()
        reply = client.post(CHAT, headers=bearer(auth_settings), json=turn())
        stream = client.post(STREAM, headers=bearer(auth_settings), json=turn())
        # Tools stay refused: the fix never grants the testing profile any tool authority.
        refused = client.post(CHAT, headers=bearer(auth_settings), json=turn("/time"))
    assert status["tools_authorized"] is False
    assert status["agent_loop"] == "off"
    assert status["autonomous_tool_selection"] is False
    assert reply.status_code == 200
    assert reply.json()["result"]["choices"][0]["message"]["content"] == (
        "fixture answer"
    )
    assert "agent_steps" not in reply.json()
    events = frames(stream.text)
    assert stream.status_code == 200 and all(kind != "error" for kind, _ in events)
    assert events[-1] == ("message", "[DONE]")
    assert refused.status_code == 403
    assert code(refused) == "tools_not_authorized_for_profile"
    assert len(inference.calls) == 2


def test_core_profile_reports_the_loop(auth_settings, tmp_path):
    """Control: the core profile reports the loop."""
    with client_for(tmp_path, LoopInference()) as client:
        status = client.get(PREFIX + "/status", headers=bearer(auth_settings)).json()
    assert status["tools_authorized"] is True
    assert status["agent_loop"] == "auto"
    assert status["autonomous_tool_selection"] is True


def test_the_loop_needs_tool_authority_and_its_prerequisites(caplog):
    """Without authority it is silently off; a missing part is logged once per service."""
    caplog.set_level(logging.WARNING)
    assert routes.agent_on(loop_service())
    for changes in ({"tools_authorized": False}, {"tools_authorized": "yes"}):
        assert not routes.agent_on(loop_service(**changes))
    assert not routes.agent_on(SimpleNamespace(chat_tools=object()))
    assert caplog.records == []
    for changes in ({"chat_tools": None}, {"inference": FixtureInference()}):
        service = loop_service(**changes)
        assert not routes.agent_on(service) and not routes.agent_on(service)
    lines = [record.getMessage() for record in caplog.records]
    assert lines == ["agent_loop_unavailable reason=missing_prerequisite"] * 2


@pytest.mark.asyncio
async def test_run_agent_still_refuses_a_profile_without_tool_authority():
    """A direct run_agent call on such a profile fails closed before any model step."""
    service = SimpleNamespace(tools_authorized=False)
    body = routes.ChatInput(**turn())
    with pytest.raises(routes.HarnessError) as raised:
        await routes.run_agent(body, uuid4(), service, {})
    assert (raised.value.code, raised.value.status) == (
        "tools_not_authorized_for_profile",
        403,
    )


# --- [7] a non-JSON CORE reply under a history policy ----------------------------------------


def html_core(request):
    """Answer /v1/models correctly and everything else with a proxy's HTML error page."""
    if request.url.path == "/v1/models":
        return httpx.Response(200, json={"data": [{"id": MODEL}]})
    return httpx.Response(
        200, text="<html>502 Bad Gateway</html>", headers={"content-type": "text/html"}
    )


@pytest.mark.parametrize("policy", [None, {"mode": "sliding-window"}])
def test_non_json_core_reply_is_a_core_fault_with_or_without_a_policy(
    auth_settings, tmp_path, policy
):
    """/chat reports the same CORE fault as /chat/stream, never the client's history policy."""
    inference = ProductInference(transport=httpx.MockTransport(html_core))
    body = turn(preset="fast")
    if policy is not None:
        body["history_policy"] = policy
    with client_for(tmp_path, inference) as client:
        reply = client.post(CHAT, headers=bearer(auth_settings), json=body)
        stream = client.post(STREAM, headers=bearer(auth_settings), json=body)
    assert (reply.status_code, code(reply)) == (502, "inference_unavailable")
    ((kind, data),) = frames(stream.text)
    assert kind == "error" and json.loads(data)["code"] == "inference_unavailable"


class RaisingInference(FixtureInference):
    """Raise one fixed error from completion."""

    def __init__(self, error):
        super().__init__()
        self.error = error

    async def complete(self, messages, **options):
        self.calls.append((messages, options))
        raise self.error


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ValueError("invalid_messages"), (422, "invalid_context_request")),
        (json.JSONDecodeError("bad", "<html>", 0), (502, "inference_unavailable")),
    ],
)
def test_policy_value_errors_still_blame_the_policy(
    auth_settings, tmp_path, error, expected
):
    """Boundary: a non-JSON ValueError under a policy keeps invalid_context_request (422)."""
    body = turn(history_policy={"mode": "sliding-window"})
    with client_for(tmp_path, RaisingInference(error)) as client:
        reply = client.post(CHAT, headers=bearer(auth_settings), json=body)
    assert (reply.status_code, code(reply)) == expected


# --- [8] the wait for the CORE slot on /chat --------------------------------------------------


def test_chat_waiting_too_long_for_admission_is_busy(
    auth_settings, tmp_path, monkeypatch
):
    """/chat answers inference_busy (503) like the stream, never a 502, and calls no model."""
    monkeypatch.setattr(routes, "ADMISSION_SECONDS", 0.05)
    inference = FixtureInference()
    with client_for(tmp_path, inference) as client:
        lock = hold_admission(client)
        try:
            busy = client.post(CHAT, headers=bearer(auth_settings), json=turn())
            stream = client.post(STREAM, headers=bearer(auth_settings), json=turn())
        finally:
            client.portal.call(lambda: asyncio.sleep(0))
            lock.release(whole=True)
        assert (busy.status_code, code(busy)) == (503, "inference_busy")
        assert json.loads(frames(stream.text)[-1][1])["code"] == "inference_busy"
        assert inference.calls == []
        # A refused wait leaks no admission: the next turn runs at once.
        again = client.post(CHAT, headers=bearer(auth_settings), json=turn())
        assert again.status_code == 200 and not lock.in_use()


class SleepyInference(FixtureInference):
    """Answer after a fixed delay, recording when composition started."""

    def __init__(self, seconds):
        super().__init__()
        self.seconds, self.started = seconds, []

    async def complete(self, messages, **options):
        self.started.append(asyncio.get_running_loop().time())
        await asyncio.sleep(self.seconds)
        return await super().complete(messages, **options)


def plain_service(inference, **extra):
    """Return the smallest service answer_chat needs for a plain turn."""
    return SimpleNamespace(
        admission=PreemptibleAdmission(),
        inference=inference,
        profile="core",
        tools_authorized=True,
        **extra,
    )


async def answer_after_wait(service, wait, seconds, options=None):
    """Hold the admission lock for ``wait`` seconds while a plain /chat turn queues behind it."""
    await service.admission.acquire()

    async def release():
        await asyncio.sleep(wait)
        service.admission.release()

    releaser = asyncio.create_task(release())
    try:
        return await routes.answer_chat(
            routes.ChatInput(**turn()),
            SimpleNamespace(
                state=SimpleNamespace(), app=SimpleNamespace(state=SimpleNamespace())
            ),
            uuid4(),
            service,
            dict(options or {}),
            None,
            None,
            None,
            seconds,
        )
    finally:
        await releaser


@pytest.mark.asyncio
async def test_a_turn_waiting_past_the_admission_bound_is_busy(monkeypatch):
    """A turn still queued when ADMISSION_SECONDS ends is inference_busy and calls no model."""
    monkeypatch.setattr(routes, "ADMISSION_SECONDS", 0.2)
    inference = SleepyInference(0.0)
    service = plain_service(inference)
    with pytest.raises(routes.HarnessError) as raised:
        await answer_after_wait(service, 0.6, 5.0)
    assert (raised.value.code, raised.value.status) == ("inference_busy", 503)
    assert inference.started == []
    assert not service.admission.locked()


@pytest.mark.asyncio
async def test_a_wait_never_eats_the_answer_bound(monkeypatch):
    """Sweep [8]: a 0.25 s wait plus a 0.25 s answer fits a 0.4 s bound; it starts on admission."""
    monkeypatch.setattr(routes, "ADMISSION_SECONDS", 1.0)
    service = plain_service(SleepyInference(0.25))
    loop = asyncio.get_running_loop()
    started = loop.time()
    reply = await answer_after_wait(service, 0.25, 0.4)
    assert reply["result"]["choices"][0]["message"]["content"] == "fixture answer"
    # The whole turn stays inside ADMISSION_SECONDS + seconds, the CLI's timeout less its slack.
    assert loop.time() - started < 1.0 + 0.4
    assert not service.admission.locked()


@pytest.mark.asyncio
async def test_a_short_wait_leaves_the_full_bound_for_the_answer():
    """Boundary: a 0.1 s wait plus a 0.1 s answer fits a 0.5 s bound and frees the slot."""
    service = plain_service(SleepyInference(0.1))
    reply = await answer_after_wait(service, 0.1, 0.5)
    assert reply["result"]["choices"][0]["message"]["content"] == "fixture answer"
    assert not service.admission.locked()


@pytest.mark.asyncio
async def test_an_answer_longer_than_its_bound_is_still_inference_unavailable():
    """Boundary: the answer itself running past its bound remains a finite 502 and frees the slot."""
    service = plain_service(SleepyInference(1.0))
    with pytest.raises(routes.HarnessError) as raised:
        await answer_after_wait(service, 0.05, 0.2)
    assert (raised.value.code, raised.value.status) == ("inference_unavailable", 502)
    assert not service.admission.locked()


def test_cli_request_timeout_covers_the_whole_server_bound(
    auth_settings, tmp_path, monkeypatch
):
    """The bound /chat gives a /tool turn after admission is the CLI's timeout less the wait and slack."""
    from apps.cli import tools as cli_tools

    seen = []

    async def capture(*args):
        seen.append(args[-1])
        return {"result": {"choices": []}, "context": {}}

    monkeypatch.setattr(routes, "answer_chat", capture)
    with client_for(tmp_path, FixtureInference()) as client:
        for command in ("time", "calc 1+1", "search aevra"):
            reply = client.post(
                CHAT, headers=bearer(auth_settings), json=turn(f"/{command}")
            )
            assert reply.status_code == 200, reply.text
    assert seen == [
        cli_tools.request_seconds(name)
        - cli_tools.SLACK_SECONDS
        - cli_tools.ADMISSION_SECONDS
        - cli_tools.PAGES_SECONDS
        - cli_tools.ROOM_SECONDS
        for name in ("time", "calc", "search")
    ]
    assert cli_tools.ADMISSION_SECONDS == routes.ADMISSION_SECONDS


# --- [9] the evicted-summary deadline ---------------------------------------------------------


class DeadlineInference(FixtureInference):
    """Record how many seconds of the summary deadline are left when the answer is composed."""

    def __init__(self):
        super().__init__()
        self.left = []

    def note(self, options):
        deadline = options.get("summary_deadline")
        self.left.append(
            None if deadline is None else deadline - asyncio.get_running_loop().time()
        )

    async def complete(self, messages, **options):
        self.note(options)
        return await super().complete(messages, **options)

    async def stream(self, messages, **options):
        self.note(options)
        async for chunk in super().stream(messages, **options):
            yield chunk


class LoopDeadlineInference(DeadlineInference, LoopInference):
    """The same with a model step, so the turn runs the (patched) agent loop first."""


def slow_agent(seconds, seen):
    """Stand in for run_agent: take ``seconds`` and decide on no tool."""

    async def agent(body, owner, service, options, **kwargs):
        seen.append(dict(options))
        await asyncio.sleep(seconds)
        return AgentResult("x")

    return agent


def test_loop_summary_deadline_starts_when_the_answer_is_composed(
    auth_settings, tmp_path, monkeypatch
):
    """A slow loop no longer eats the opted-in summary's 120 s; the loop itself gets no deadline."""
    seen = []
    monkeypatch.setattr(routes, "run_agent", slow_agent(0.5, seen))
    inference = LoopDeadlineInference()
    with client_for(tmp_path, inference) as client:
        reply = client.post(
            CHAT,
            headers=bearer(auth_settings),
            json=turn(history_policy=SUMMARY_POLICY),
        )
    assert reply.status_code == 200
    assert "summary_deadline" not in seen[0] and "summary_cache" in seen[0]
    (left,) = inference.left
    assert routes.SUMMARY_SECONDS - 0.2 < left <= routes.SUMMARY_SECONDS


def test_loop_summary_deadline_never_passes_the_route_bound(
    auth_settings, tmp_path, monkeypatch
):
    """Boundary: with little of the turn's bound left, the summary deadline is that bound."""
    monkeypatch.setattr(routes, "run_agent", slow_agent(0.5, []))
    monkeypatch.setattr(routes, "agent_seconds", lambda service: 1.0)
    inference = LoopDeadlineInference()
    with client_for(tmp_path, inference) as client:
        reply = client.post(
            CHAT,
            headers=bearer(auth_settings),
            json=turn(history_policy=SUMMARY_POLICY),
        )
    assert reply.status_code == 200
    (left,) = inference.left
    assert 0 < left <= 0.5


@pytest.mark.asyncio
async def test_plain_summary_deadline_starts_after_admission():
    """A turn that waited for the CORE slot still gets the summary's full 120 s when its bound allows."""
    inference = DeadlineInference()
    service = plain_service(inference)
    await answer_after_wait(service, 0.5, 200, {"summary_cache": object()})
    (left,) = inference.left
    assert routes.SUMMARY_SECONDS - 0.2 < left <= routes.SUMMARY_SECONDS


def test_stream_sets_the_summary_deadline_only_when_asked(auth_settings, tmp_path):
    """The stream composes with a fresh deadline when opted in and none otherwise."""
    inference = DeadlineInference()
    with client_for(tmp_path, inference) as client:
        for policy in (SUMMARY_POLICY, {"mode": "sliding-window"}, None):
            body = turn() if policy is None else turn(history_policy=policy)
            response = client.post(STREAM, headers=bearer(auth_settings), json=body)
            assert frames(response.text)[-1] == ("message", "[DONE]")
    first, without_summary, without_policy = inference.left
    assert routes.SUMMARY_SECONDS - 0.5 < first <= routes.SUMMARY_SECONDS
    assert without_summary is None and without_policy is None


def test_with_summary_deadline_leaves_turns_without_a_summary_unchanged():
    """No summary cache means no summary was requested: the options pass through as they are."""
    options = {"preset": "fast"}
    assert routes.with_summary_deadline(options, 1.0) is options


# --- [10] the audit status of index refusals --------------------------------------------------


def test_index_refusals_are_audited_with_their_real_status(
    auth_settings, tmp_path, caplog
):
    """The product audit line records the status the client got, not a 500."""
    caplog.set_level(logging.INFO)
    with client_for(tmp_path, FixtureInference()) as client:
        client.app.state.index_service = None
        posted = client.post(
            PREFIX + "/index",
            headers=bearer(auth_settings),
            json={"file_id": str(uuid4())},
        )
        read = client.get(
            PREFIX + f"/index/status/{uuid4()}", headers=bearer(auth_settings)
        )
        listed = client.get(PREFIX + "/index/status", headers=bearer(auth_settings))
    assert (posted.status_code, read.status_code, listed.status_code) == (
        503,
        503,
        200,
    )
    lines = {
        record.getMessage().split(" route=")[1]
        for record in caplog.records
        if record.getMessage().startswith("product_api_request")
        and "/index" in record.getMessage()
    }
    assert lines == {
        "/api/v1/harness/index status=503",
        "/api/v1/harness/index/status/{file_id} status=503",
        "/api/v1/harness/index/status status=200",
    }


# --- [35] an oversized, corrupt or unreadable owner memory file (store v2, ADR-207) -------------


def memory_path(tmp_path, owner):
    """Return the owner's v2 memory document under the composed state directory."""
    return tmp_path / "state" / "memory" / str(owner) / "memory.json"


def memory_turns(client, settings, index=0):
    """GET /memory, then one /chat and one /chat/stream turn for one principal."""
    headers = bearer(settings, index)
    return (
        client.get(PREFIX + "/memory", headers=headers),
        client.post(CHAT, headers=headers, json=turn()),
        client.post(STREAM, headers=headers, json=turn()),
    )


@pytest.mark.parametrize(
    "content, status, expected",
    [
        (b"{not json", 503, "memory_corrupt"),
        (b'{"schema_version": 1}', 503, "memory_corrupt"),
        (b" " * (MAX_FILE_BYTES + 1), 413, "memory_too_large"),
    ],
)
def test_a_bad_memory_document_never_blocks_chat(
    auth_settings, tmp_path, content, status, expected
):
    """GET /memory reports the finite code; chat answers without a memory block."""
    inference = FixtureInference()
    with client_for(tmp_path, inference, state=True) as client:
        path = memory_path(tmp_path, auth_settings["principals"][0])
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_bytes(content)
        refused, reply, stream = memory_turns(client, auth_settings)
        other = memory_turns(client, auth_settings, 1)
    assert (refused.status_code, code(refused)) == (status, expected)
    assert reply.status_code == 200 and stream.status_code == 200
    assert "data: [DONE]" in stream.text
    assert all("memory" not in options for _, options in inference.calls)
    # The bad document is never overwritten.
    assert path.read_bytes() == content
    assert [response.status_code for response in other] == [200, 200, 200]
    assert other[0].json()["entries"] == []


def test_memory_entries_at_the_entry_cap_reach_the_composer(auth_settings, tmp_path):
    """Boundary: an entry of exactly MAX_ENTRY_CHARS is saved and reaches both chat routes."""
    inference = FixtureInference()
    text = "a" * MAX_ENTRY_CHARS
    with client_for(tmp_path, inference, state=True) as client:
        headers = bearer(auth_settings)
        added = client.post(
            PREFIX + "/memory/entries",
            headers=headers,
            json={"text": text, "kind": "fact"},
        )
        over = client.post(
            PREFIX + "/memory/entries",
            headers=headers,
            json={"text": text + "b", "kind": "fact"},
        )
        _, reply, stream = memory_turns(client, auth_settings)
        other = memory_turns(client, auth_settings, 1)
    assert added.status_code == 201, added.text
    assert (over.status_code, code(over)) == (422, "memory_entry_too_long")
    assert reply.status_code == 200 and stream.status_code == 200
    memories = [options.get("memory") for _, options in inference.calls]
    assert memories[:2] == ["- (fact) " + text] * 2
    # The other owner's turns carry no memory at all.
    assert memories[2:] == [None, None]
    assert other[0].json()["entries"] == []


def test_unreadable_memory_file_is_reported_and_chat_continues(auth_settings, tmp_path):
    """An I/O fault on the memory document is a finite code on GET, never a failed turn."""
    inference = FixtureInference()
    with client_for(tmp_path, inference, state=True) as client:
        path = memory_path(tmp_path, auth_settings["principals"][0])
        # A directory at the file's path makes the read fail.
        path.mkdir(mode=0o700, parents=True)
        refused, reply, stream = memory_turns(client, auth_settings)
    assert (refused.status_code, code(refused)) == (503, "memory_corrupt")
    assert reply.status_code == 200 and stream.status_code == 200
    assert all("memory" not in options for _, options in inference.calls)


# --- ADR-207 item 6: a capped answer is named in the audit line ---------------------------------


def test_an_answer_cut_at_the_preset_cap_is_logged_by_finish_reason(
    auth_settings, tmp_path, caplog
):
    """The live 56 s 502 matched a fast answer running to 4096 tokens; the log now says so."""
    caplog.set_level(logging.WARNING)
    error = GatewayError(
        "Model completion not verified: status=INCOMPLETE, finish_reason=length, "
        "usage={'completion_tokens': 4096}",
        status_code=502,
    )
    with client_for(tmp_path, RaisingInference(error)) as client:
        reply = client.post(
            CHAT, headers=bearer(auth_settings), json=turn(preset="fast")
        )
    assert (reply.status_code, code(reply)) == (502, "inference_unavailable")
    assert (
        "product_cli_chat_inference_failed error=GatewayError finish_reason=length"
        in caplog.text
    )


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            GatewayError(
                "Model completion not verified: status=ERROR, finish_reason=None, "
                "usage=None"
            ),
            "None",
        ),
        (
            GatewayError("llama-server is unavailable", status_code=503),
            None,
        ),
        (
            RuntimeError(
                "Model completion not verified: status=X, finish_reason=length"
            ),
            None,
        ),
    ],
)
def test_unverified_finish_reason_reads_only_the_gateway_refusal(error, expected):
    assert routes.unverified_finish_reason(error) == expected
