"""Context usage and compaction routes, stream context frame and decision context (ADR-208 §4.4-4.5)."""

import asyncio
import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.core.model_config import get_model_profile
from apps.harness import context_routes, routes
from apps.harness.inference import (
    DECISION_HISTORY_CONTEXT,
    ProductInference,
    decision_history_policy,
)
from apps.harness.main import compose
from apps.harness.service import AdmissionPreempted
from src.application.services import compact_summary as cs
from src.application.services.context_reduction import HistoryPolicy
from tests.test_product_harness import PREFIX, bearer, fixture_assets

LOGGER = logging.getLogger(__name__)
USAGE = PREFIX + "/context/usage"
COMPACT = PREFIX + "/context/compact"
STREAM = PREFIX + "/chat/stream"
MODEL = get_model_profile("core")["model_id"]
ARTIFACT = "1b2c3d4e-0000-4000-8000-000000000001"
HISTORY = [
    {"role": "user", "content": "Kho Đà Nẵng giữ kệ VK-634R cho dự án Sấu Non."},
    {"role": "assistant", "content": "Đã ghi nhận kệ VK-634R."},
    {"role": "user", "content": "Không được giao hàng sau 18:00 ở cổng K-27."},
    {"role": "assistant", "content": "Hiểu rồi."},
]
CURRENT = {"role": "user", "content": "Tóm tắt các ràng buộc giúp mình."}
V3_OUTPUT = {
    "version": 3,
    "items": [
        {
            "section": "fact",
            "pair": 1,
            "quotes": ["Kho Đà Nẵng giữ kệ VK-634R cho dự án Sấu Non."],
            "text": "Kho Đà Nẵng giữ kệ VK-634R cho dự án Sấu Non",
            "replaces": None,
        }
    ],
    "retire": [],
    "uncertain": [],
}


def frames(text):
    """Split an SSE body into (event, data) pairs."""
    result = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        event, data = "message", None
        for line in block.split("\n"):
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data = line[6:]
        result.append((event, data))
    return result


class Backend:
    """A char-count tokenizer, a JSON completion for plans and summaries, and a stream."""

    def __init__(self, content=None, timings=None):
        self.content = json.dumps(V3_OUTPUT if content is None else content)
        self.timings = timings
        self.payloads, self.counted = [], 0

    def __call__(self, request):
        path = request.url.path
        if path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": MODEL}]})
        if path == "/apply-template":
            self.counted += 1
            messages = json.loads(request.content)["messages"]
            return httpx.Response(
                200, json={"prompt": json.dumps(messages, ensure_ascii=False)}
            )
        if path == "/tokenize":
            prompt = json.loads(request.content)["content"]
            return httpx.Response(200, json={"tokens": [0] * (len(prompt) // 4)})
        if path == "/v1/chat/completions":
            payload = json.loads(request.content)
            self.payloads.append(payload)
            if payload.get("stream"):
                text = 'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
                final = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
                if self.timings:
                    final["timings"] = self.timings
                text += "data: " + json.dumps(final) + "\n\n"
                text += "data: [DONE]\n\n"
                return httpx.Response(
                    200, text=text, headers={"content-type": "text/event-stream"}
                )
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"role": "assistant", "content": self.content},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"completion_tokens": 40},
                },
            )
        raise AssertionError(path)


def client_for(tmp_path, inference):
    app = compose(FastAPI(), inference=inference, asset_root=fixture_assets(tmp_path))
    return TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    )


def product(backend=None):
    backend = backend or Backend()
    return ProductInference(transport=httpx.MockTransport(backend)), backend


def summary_json(covered=2, **extra):
    data = dict(
        version=3,
        prompt_sha256=cs.PROMPT_SHA256,
        model_id=MODEL,
        covered_pairs=covered,
        items=[
            dict(
                id="s1",
                section="fact",
                pair=1,
                source="user",
                text="Kho Đà Nẵng giữ kệ VK-634R",
                quotes=["Kho Đà Nẵng giữ kệ VK-634R"],
            )
        ],
        artifacts=[],
        pinned=[],
    )
    data.update(extra)
    return data


def total(usage):
    return sum(row["tokens"] for row in usage["categories"] if row["in_request"])


# --- /context/usage ----------------------------------------------------------------------


def test_usage_of_a_draft_sums_and_resolves_auto_to_deep(auth_settings, tmp_path):
    inference, backend = product()
    with client_for(tmp_path, inference) as client:
        response = client.post(
            USAGE,
            headers=bearer(auth_settings),
            json={
                "messages": HISTORY + [CURRENT],
                "preset": "auto",
                "auto_compact": "auto",
                "turn_tools": [
                    {"message": 0, "calls": [{"tool": "web.search", "state": "done"}]}
                ],
            },
        )
    assert response.status_code == 200
    usage = response.json()
    assert usage["request"] == "draft" and usage["exact"] is True
    assert usage["preset"] == "deep" and usage["preset_assumed"] is True
    assert usage["input_limit"] == 23808 and usage["probe"] is False
    assert total(usage) == usage["input_tokens"]
    assert usage["auto_compact"]["trigger_tokens"] == int(0.85 * 23808)
    messages = {row["id"]: row for row in usage["categories"]}["messages"]
    assert {child["id"]: child for child in messages["children"]}["tool_stubs"][
        "tokens"
    ] > 0
    # No generation: only the model check and token counts reached CORE.
    assert backend.payloads == []


def test_usage_probe_and_a_greeting_shortcut(auth_settings, tmp_path):
    inference, _ = product()
    with client_for(tmp_path, inference) as client:
        probe = client.post(
            USAGE,
            headers=bearer(auth_settings),
            json={"messages": HISTORY, "preset": "deep", "detail": True},
        )
        greeting = client.post(
            USAGE,
            headers=bearer(auth_settings),
            json={"messages": [{"role": "user", "content": "Hi"}], "preset": "auto"},
        )
    usage = probe.json()
    assert probe.status_code == 200 and usage["probe"] is True
    messages = {row["id"]: row for row in usage["categories"]}["messages"]
    current = {child["id"]: child for child in messages["children"]}["current"]
    assert current["tokens"] > 0 and [row["count"] for row in messages["pairs"]] == [
        1,
        1,
    ]
    assert greeting.json()["preset_assumed"] is False
    assert greeting.json()["preset"] != "auto"


@pytest.mark.asyncio
async def test_a_newer_usage_call_supersedes_the_running_one(auth_settings, tmp_path):
    """The latest measurement wins: the older computation is cancelled and answers 409."""
    inference, _ = product()
    app = compose(FastAPI(), inference=inference, asset_root=fixture_assets(tmp_path))
    async with app.router.lifespan_context(app):
        started, cancelled, calls = asyncio.Event(), [], []
        real = inference.usage

        async def usage(messages, **options):
            calls.append(options.get("detail"))
            if len(calls) == 1:
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.append(True)
                    raise
            return await real(messages, **options)

        inference.usage = usage
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 49001))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:7090"
        ) as client:
            older = asyncio.create_task(
                client.post(
                    USAGE,
                    headers=bearer(auth_settings),
                    json={"messages": HISTORY + [CURRENT], "detail": True},
                )
            )
            await asyncio.wait_for(started.wait(), 5)
            newer = await client.post(
                USAGE, headers=bearer(auth_settings), json={"messages": [CURRENT]}
            )
            older = await asyncio.wait_for(older, 5)
        assert app.state.context_usage_tasks == {}
    assert newer.status_code == 200 and newer.json()["exact"] is True
    assert older.status_code == 409
    assert older.json()["detail"]["code"] == "context_usage_superseded"
    assert cancelled == [True] and calls == [True, False]


def test_usage_writes_no_archive_entry_for_a_history_policy(
    auth_settings, tmp_path, monkeypatch
):
    """A count has no side effects: extractive-compact evictions are not archived."""
    seen = []
    dry = context_routes.dry_archive

    def recording(raw):
        seen.append(len(raw))
        return dry(raw)

    monkeypatch.setattr(context_routes, "dry_archive", recording)
    inference, _ = product()
    history = HISTORY + [
        {"role": "user", "content": "Đợt thử nghiệm bắt đầu thứ Hai tuần sau."},
        {"role": "assistant", "content": "Đã ghi nhận lịch thử nghiệm."},
    ]
    with client_for(tmp_path, inference) as client:
        service = client.app.state.product_harness
        for _ in range(3):
            response = client.post(
                USAGE,
                headers=bearer(auth_settings),
                json={
                    "messages": history + [CURRENT],
                    "history_policy": {"mode": "extractive-compact", "window_turns": 1},
                },
            )
            assert response.status_code == 200
            assert response.json()["exact"] is False
        assert service.context_archive.entries == {}
    # The reduced path did evict history, so the real archive would have stored it.
    assert len(seen) == 3 and all(seen)


def test_usage_takes_no_admission_while_the_slot_is_held(auth_settings, tmp_path):
    inference, _ = product()
    with client_for(tmp_path, inference) as client:
        admission = client.app.state.product_harness.admission
        client.portal.call(admission.acquire)
        try:
            response = client.post(
                USAGE, headers=bearer(auth_settings), json={"messages": [CURRENT]}
            )
        finally:
            admission.release()
    assert response.status_code == 200 and response.json()["exact"] is True


@pytest.mark.parametrize(
    "extra,code",
    [
        (
            {
                "compact": {"summary": None, "covered_pairs": 0},
                "history_policy": {"mode": "sliding-window"},
            },
            "compact_policy_conflict",
        ),
        (
            {
                "turn_tools": [
                    {"message": 4, "calls": [{"tool": "web.search", "state": "done"}]}
                ]
            },
            "turn_tools_invalid",
        ),
        (
            {
                "compact": {
                    "summary": summary_json(items=[{"id": "x"}]),
                    "covered_pairs": 2,
                }
            },
            "compact_invalid",
        ),
        (
            {"compact": {"summary": summary_json(), "covered_pairs": 5}},
            "compact_invalid",
        ),
        (
            {
                "compact": {
                    "summary": summary_json(
                        artifacts=[dict(pair=1, tool="mcp.github", state="done")]
                    ),
                    "covered_pairs": 2,
                }
            },
            "compact_invalid",
        ),
    ],
    ids=[
        "policy_conflict",
        "turn_tools",
        "summary_schema",
        "covered_mismatch",
        "unknown_tool",
    ],
)
@pytest.mark.parametrize("path", [USAGE, STREAM], ids=["usage", "stream"])
def test_invalid_new_fields_are_finite_422(auth_settings, tmp_path, extra, code, path):
    inference, backend = product()
    with client_for(tmp_path, inference) as client:
        response = client.post(
            path,
            headers=bearer(auth_settings),
            json={"messages": HISTORY + [CURRENT], **extra},
        )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == code
    assert backend.payloads == []


def test_usage_overflow_and_counter_failure(auth_settings, tmp_path):
    huge = {"role": "user", "content": "x" * 200000}
    inference, _ = product()

    def broken(request):
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": MODEL}]})
        return httpx.Response(500)

    with client_for(tmp_path, inference) as client:
        overflow = client.post(
            USAGE,
            headers=bearer(auth_settings),
            json={"messages": [huge], "preset": "deep"},
        )
    assert overflow.status_code == 422
    assert overflow.json()["detail"]["code"] == "context_overflow"
    failing = ProductInference(transport=httpx.MockTransport(broken))
    second = tmp_path / "second"
    second.mkdir()
    with client_for(second, failing) as client:
        response = client.post(
            USAGE, headers=bearer(auth_settings), json={"messages": [CURRENT]}
        )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "inference_unavailable"


# --- /context/compact --------------------------------------------------------------------


def compact_body(**extra):
    body = {"messages": HISTORY, "mode": "manual", "keep_recent": 0}
    body.update(extra)
    return body


def test_compact_streams_running_then_the_summary(auth_settings, tmp_path, caplog):
    inference, backend = product()
    with caplog.at_level(logging.INFO), client_for(tmp_path, inference) as client:
        response = client.post(
            COMPACT,
            headers=bearer(auth_settings),
            json=compact_body(
                turn_tools=[
                    {
                        "message": 2,
                        "calls": [
                            {
                                "tool": "doc.create_docx",
                                "state": "done",
                                "artifacts": [ARTIFACT],
                            },
                            {"tool": "mcp.github", "state": "done"},
                        ],
                    }
                ]
            ),
        )
    assert response.status_code == 200
    events = frames(response.text)
    assert [kind for kind, _ in events] == ["status", "compact"]
    assert json.loads(events[0][1]) == {"state": "running"}
    result = json.loads(events[1][1])
    assert result["covered_messages"] == 4 and result["status"] == "applied"
    summary = cs.SummaryV3.model_validate(result["summary"])
    assert summary.covered_pairs == 2 and summary.items[0].id == "s1"
    assert [row.tool for row in summary.artifacts] == ["doc.create_docx"]
    payload = backend.payloads[0]
    assert payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert payload["max_tokens"] == cs.MAX_TOKENS and payload["temperature"] == 0
    assert payload["response_format"]["type"] == "json_schema"
    assert "context_compact_completed" in caplog.text
    assert "Kho Đà Nẵng" not in caplog.text


def test_compact_incremental_offsets_pair_numbers(auth_settings, tmp_path):
    output = dict(V3_OUTPUT)
    output["items"] = [dict(V3_OUTPUT["items"][0], pair=3)]
    inference, backend = product(Backend(output))
    with client_for(tmp_path, inference) as client:
        response = client.post(
            COMPACT,
            headers=bearer(auth_settings),
            json=compact_body(previous=summary_json(covered=2)),
        )
    result = json.loads(frames(response.text)[-1][1])
    assert result["summary"]["covered_pairs"] == 4
    assert [item["id"] for item in result["summary"]["items"]] == ["s1", "s2"]
    packet = json.loads(backend.payloads[0]["messages"][1]["content"])
    assert [row["pair"] for row in packet["user"]] == [3, 4]


def test_compact_with_nothing_to_cover_is_refused_before_admission(
    auth_settings, tmp_path, monkeypatch
):
    """keep_recent auto keeps the few short pairs, so no slot is taken (no preemption)."""
    monkeypatch.setattr(context_routes, "ADMISSION_SECONDS", 0.2)
    inference, backend = product()
    with client_for(tmp_path, inference) as client:
        admission = client.app.state.product_harness.admission
        client.portal.call(admission.acquire)
        try:
            response = client.post(
                COMPACT,
                headers=bearer(auth_settings),
                json=compact_body(keep_recent="auto", mode="auto"),
            )
        finally:
            admission.release()
    events = frames(response.text)
    assert [kind for kind, _ in events] == ["error"]
    assert json.loads(events[0][1])["code"] == "compact_nothing"
    assert backend.payloads == [] and backend.counted > 0


def test_a_failed_precheck_lets_the_compaction_decide(
    auth_settings, tmp_path, monkeypatch
):
    inference, backend = product()

    async def broken(pairs, **options):
        raise OSError("counter down")

    monkeypatch.setattr(inference, "compact_candidates", broken)
    with client_for(tmp_path, inference) as client:
        response = client.post(
            COMPACT,
            headers=bearer(auth_settings),
            json=compact_body(keep_recent="auto"),
        )
        assert not client.app.state.product_harness.admission.locked()
    events = frames(response.text)
    assert [kind for kind, _ in events] == ["status", "error"]
    assert json.loads(events[-1][1])["code"] == "compact_nothing"
    assert backend.payloads == []


def test_compact_nothing_and_profile_refusal(auth_settings, tmp_path):
    inference, backend = product()
    with client_for(tmp_path, inference) as client:
        nothing = client.post(
            COMPACT, headers=bearer(auth_settings), json=compact_body(keep_recent=2)
        )
        client.app.state.product_harness.profile = "lite"
        refused = client.post(
            COMPACT, headers=bearer(auth_settings), json=compact_body()
        )
        assert not client.app.state.product_harness.admission.locked()
    assert frames(nothing.text)[-1][0] == "error"
    assert json.loads(frames(nothing.text)[-1][1])["code"] == "compact_nothing"
    assert frames(refused.text) == [
        (
            "error",
            json.dumps(
                {
                    "code": "compact_unavailable_for_profile",
                    "message": routes.STREAM_MESSAGES[
                        "compact_unavailable_for_profile"
                    ],
                }
            ),
        )
    ]
    assert backend.payloads == []


@pytest.mark.parametrize(
    "body,code",
    [
        ({"messages": HISTORY[:3]}, "compact_input_invalid"),
        ({"messages": [HISTORY[1], HISTORY[0]]}, "compact_input_invalid"),
        ({"messages": HISTORY, "keep_recent": 9}, "compact_input_invalid"),
        ({"messages": HISTORY, "previous": {"version": 3}}, "compact_invalid"),
        (
            {
                "messages": HISTORY,
                "turn_tools": [
                    {"message": 1, "calls": [{"tool": "web.search", "state": "done"}]}
                ],
            },
            "turn_tools_invalid",
        ),
    ],
    ids=["odd", "order", "keep_recent", "previous", "turn_tools"],
)
def test_compact_input_validation(auth_settings, tmp_path, body, code):
    inference, _ = product()
    with client_for(tmp_path, inference) as client:
        response = client.post(COMPACT, headers=bearer(auth_settings), json=body)
    assert response.status_code == 422 and response.json()["detail"]["code"] == code


def test_compact_waits_then_reports_busy(auth_settings, tmp_path, monkeypatch):
    monkeypatch.setattr(context_routes, "ADMISSION_SECONDS", 0.2)
    inference, backend = product()
    with client_for(tmp_path, inference) as client:
        admission = client.app.state.product_harness.admission
        client.portal.call(admission.acquire)
        try:
            response = client.post(
                COMPACT, headers=bearer(auth_settings), json=compact_body()
            )
        finally:
            admission.release()
    events = frames(response.text)
    assert events[0] == (
        "status",
        json.dumps({"state": "waiting", "holder": "inference"}),
    )
    assert json.loads(events[-1][1])["code"] == "inference_busy"
    assert backend.payloads == []


class BlockingCompact:
    """A compact port that blocks until cancelled and records it."""

    def __init__(self):
        self.started, self.cancelled = asyncio.Event(), False

    async def compact(self, pairs, **options):
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


def scope_for(path, token):
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"127.0.0.1:7090"),
            (b"authorization", token),
            (b"content-type", b"application/json"),
        ],
        "client": ("127.0.0.1", 49001),
        "server": ("127.0.0.1", 7090),
    }


@pytest.mark.asyncio
async def test_compact_preempts_background_work_and_a_disconnect_cancels_it(
    auth_settings, tmp_path, caplog
):
    """Foreground admission cancels a P2 background holder; a disconnect cancels the call."""
    inference, _ = product()
    app = compose(FastAPI(), inference=inference, asset_root=fixture_assets(tmp_path))
    body = json.dumps(compact_body()).encode()
    token = bearer(auth_settings)["Authorization"].encode()
    async with app.router.lifespan_context(app):
        service = app.state.product_harness
        blocking = BlockingCompact()
        service.inference = blocking
        admission = service.admission
        preempted = asyncio.Event()
        holding = asyncio.Event()

        async def memory_job():
            try:
                async with admission.background():
                    holding.set()
                    await asyncio.Event().wait()
            except AdmissionPreempted:
                preempted.set()

        job = asyncio.create_task(memory_job())
        await asyncio.wait_for(holding.wait(), 5)
        disconnect, messages, delivered = asyncio.Event(), [], False

        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            messages.append(message)

        with caplog.at_level(logging.INFO):
            call = asyncio.create_task(app(scope_for(COMPACT, token), receive, send))
            await asyncio.wait_for(preempted.wait(), 5)
            await asyncio.wait_for(blocking.started.wait(), 5)
            assert admission.locked()
            disconnect.set()
            await asyncio.wait_for(call, 5)
        await asyncio.wait_for(job, 5)
        assert blocking.cancelled
        assert not admission.locked() and not admission._lock.locked()
        assert "context_compact_cancelled" in caplog.text


# --- chat stream context frame -----------------------------------------------------------


def test_stream_context_frame_carries_usage_compact_and_fallback(
    auth_settings, tmp_path, caplog
):
    timings = {"prompt_n": 120, "cache_n": 800, "prompt_ms": 33.3, "predicted_n": 5}
    inference, backend = product(Backend(timings=timings))
    with caplog.at_level(logging.INFO), client_for(tmp_path, inference) as client:
        plain = client.post(
            STREAM,
            headers=bearer(auth_settings),
            json={"messages": HISTORY + [CURRENT], "preset": "fast"},
        )
        compacted = client.post(
            STREAM,
            headers=bearer(auth_settings),
            json={
                "messages": HISTORY + [CURRENT],
                "preset": "fast",
                "auto_compact": "60",
                "compact": {"summary": summary_json(), "covered_pairs": 2},
            },
        )
    context = json.loads(frames(plain.text)[0][1])
    assert context["compact"] is None and context["fallback_dropped_pairs"] == 0
    usage = context["usage"]
    assert usage["request"] == "answer" and usage["exact"] is True
    assert usage["input_tokens"] == context["input_tokens"] == total(usage)
    assert usage["auto_compact"]["value"] == "off" and usage["decision"] is None
    context = json.loads(frames(compacted.text)[0][1])
    assert (
        context["compact"]["applied"] is True
        and context["compact"]["covered_pairs"] == 2
    )
    assert context["compact"]["summary_tokens"] > 0
    assert context["usage"]["auto_compact"]["value"] == "60"
    sent = backend.payloads[-1]["messages"]
    assert sent[1]["content"].startswith("[Host: earlier messages summarized]")
    assert "<history_summary>" in sent[1]["content"]
    assert (
        "product_stream_timings prompt_n=120 cache_n=800 prompt_ms=33 predicted_n=5"
        in caplog.text
    )


def test_status_reports_compaction(auth_settings, tmp_path):
    inference, _ = product()
    with client_for(tmp_path, inference) as client:
        status = client.get(PREFIX + "/status", headers=bearer(auth_settings)).json()
    assert status["context_compaction"] == "compact-v3"
    # Auto by owner decision on 2026-12-10 (ADR-208 Amendment 1), mirrored from the browser.
    assert status["context_auto_compact_default"] == "auto"
    assert routes.CONTEXT_AUTO_COMPACT_DEFAULT == "auto"


def test_status_default_mirrors_the_browser_default():
    """The /status mirror must equal DEFAULT_AUTO_COMPACT in preferences.js (ADR-208 §14.7)."""
    source = (
        Path(routes.__file__).resolve().parent / "static/aevra/preferences.js"
    ).read_text(encoding="utf-8")
    found = re.findall(
        r'^export const DEFAULT_AUTO_COMPACT = "([^"]*)";$', source, flags=re.MULTILINE
    )
    assert len(found) == 1
    assert found[0] == routes.CONTEXT_AUTO_COMPACT_DEFAULT


def test_usage_decision_is_merged_into_the_context_frame():
    frame = b'event: context\ndata: {"usage": {"decision": null, "exact": true}}\n\n'
    patched = routes.with_usage_decision(frame, {"input_tokens": 10, "tools_tokens": 4})
    payload = json.loads(patched.split(b"data: ", 1)[1])
    assert payload["usage"]["decision"] == {"input_tokens": 10, "tools_tokens": 4}
    assert routes.with_usage_decision(frame, None) == frame
    no_usage = b'event: context\ndata: {"usage": null}\n\n'
    assert routes.with_usage_decision(no_usage, {"input_tokens": 1}) == no_usage


def test_usage_decision_adds_the_measured_skill_catalog_sub_row():
    """ADR-210 §6.4: the decision's catalog tokens become a "skills" child outside the total."""
    frame = (
        b'event: context\ndata: {"usage": {"categories": '
        b'[{"id": "skills", "tokens": 7, "in_request": true}]}}\n\n'
    )
    plain = routes.with_usage_decision(frame, {"input_tokens": 10, "tools_tokens": 4})
    (row,) = json.loads(plain.split(b"data: ", 1)[1])["usage"]["categories"]
    assert "children" not in row
    meter = {"input_tokens": 10, "tools_tokens": 4, "skill_catalog_tokens": 3}
    patched = routes.with_usage_decision(frame, meter)
    (row,) = json.loads(patched.split(b"data: ", 1)[1])["usage"]["categories"]
    assert row["tokens"] == 7
    assert row["children"] == [
        {"id": "skill_catalog", "tokens": 3, "in_request": False}
    ]


# --- decision step -----------------------------------------------------------------------

CATALOG = [
    {
        "name": "web.search",
        "effect": "R",
        "description": "Search the web.",
        "args": {
            "type": "object",
            "additionalProperties": False,
            "required": ["query"],
            "properties": {"query": {"type": "string"}},
        },
    }
]


@pytest.mark.asyncio
async def test_decision_meter_records_tool_tokens_without_changing_bytes():
    plain, backend_plain = product()
    await plain.action([CURRENT], catalog=CATALOG)
    metered, backend = product()
    meter = {}
    await metered.action([CURRENT], catalog=CATALOG, usage_meter=meter)
    assert backend.payloads == backend_plain.payloads
    assert meter["decision"]["input_tokens"] > meter["decision"]["tools_tokens"] > 0
    before = backend.counted
    await metered.action([CURRENT], catalog=CATALOG, usage_meter=meter)
    # Recorded once: the second decision adds no meter count.
    assert backend.counted - before == backend_plain.counted


class RecordingInference(ProductInference):
    """Record the keyword arguments each plan() call receives."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.plans = []

    async def plan(self, messages, **options):
        self.plans.append(options)
        return json.dumps({"type": "answer"}), {}


@pytest.mark.asyncio
async def test_plan_gets_history_context_only_when_present():
    inference = RecordingInference()
    await inference.action([CURRENT], catalog=CATALOG)
    assert not set(DECISION_HISTORY_CONTEXT) & set(inference.plans[-1])
    compact = {"summary": None, "covered_pairs": 0}
    rows = [{"message": 0, "calls": [{"tool": "web.search", "state": "done"}]}]
    policy = HistoryPolicy(mode="sliding-window", window_turns=3)
    await inference.action(
        HISTORY + [CURRENT],
        catalog=CATALOG,
        compact=compact,
        turn_tools=rows,
        decision_history_policy=policy,
        history_policy=policy,
    )
    sent = inference.plans[-1]
    assert sent["compact"] == compact and sent["turn_tools"] == rows
    assert sent["decision_history_policy"] == policy
    assert "history_policy" not in sent


def test_decision_history_policy_is_derived_only_with_history():
    full = HistoryPolicy(
        mode="token-budget",
        window_turns=5,
        pinned_turns=(1,),
        working_state=True,
        evicted_summary=True,
        history_offset=3,
    )
    assert decision_history_policy(full, [CURRENT]) is None
    assert decision_history_policy(None, HISTORY + [CURRENT]) is None
    derived = decision_history_policy(full, HISTORY + [CURRENT])
    assert derived.mode == "token-budget" and derived.window_turns == 5
    assert derived.pinned_turns == (1,)
    assert not derived.working_state and not derived.evicted_summary
    assert derived.history_offset == 0 and derived.carried_state == ()
    extractive = HistoryPolicy(mode="extractive-compact", recall_ids=())
    assert (
        decision_history_policy(extractive, HISTORY + [CURRENT]).mode
        == "sliding-window"
    )


@pytest.mark.asyncio
async def test_derived_policy_adds_no_rule_text_to_the_decision():
    plain, backend_plain = product()
    await plain.action(HISTORY + [CURRENT], catalog=CATALOG)
    derived, backend = product()
    await derived.action(
        HISTORY + [CURRENT],
        catalog=CATALOG,
        decision_history_policy=HistoryPolicy(mode="sliding-window"),
    )
    assert (
        backend.payloads[0]["messages"][0] == backend_plain.payloads[0]["messages"][0]
    )
    assert backend.payloads[0]["messages"][1:3] == HISTORY[:2]


class FakeRegistry:
    """Record the taint and stand in for the tool registry."""

    instances = []

    def __init__(self, *args, **kwargs):
        self.tainted_by = []
        FakeRegistry.instances.append(self)

    def note_external_read(self, name):
        self.tainted_by.append(name)

    def creation_seconds(self):
        return 0


class FakeLoop:
    """Record the options the loop receives."""

    seen = []

    def __init__(self, *args, **kwargs):
        pass

    async def run(self, messages, **options):
        FakeLoop.seen.append(options)
        return SimpleNamespace(
            steps=[], observations=[], decision="answer", artifacts=[]
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("assistant_note", [True, False], ids=["tainted", "clean"])
async def test_run_agent_taints_memory_for_assistant_notes(monkeypatch, assistant_note):
    monkeypatch.setattr(routes, "ToolRegistry", FakeRegistry)
    monkeypatch.setattr(routes, "AgentLoop", FakeLoop)
    FakeRegistry.instances.clear()
    FakeLoop.seen.clear()
    items = summary_json()["items"]
    if assistant_note:
        items = items + [
            dict(
                id="s2",
                section="assistant_note",
                pair=1,
                source="assistant",
                text="VK-634R",
                quotes=["Đã ghi nhận kệ VK-634R."],
            )
        ]
    body = routes.ChatInput.model_validate(
        {
            "messages": HISTORY + [CURRENT],
            "compact": {"summary": summary_json(items=items), "covered_pairs": 2},
            "history_policy": None,
        }
    )
    service = SimpleNamespace(
        tools_authorized=True,
        agent_loop="auto",
        inference=SimpleNamespace(action=None),
        chat_tools=object(),
        skills=SimpleNamespace(catalog_for=lambda owner: []),
        profile="core",
        mcp_registry=None,
    )
    options, _ = routes.chat_options(body, "owner", service)
    await routes.run_agent(body, "owner", service, options)
    registry = FakeRegistry.instances[-1]
    assert registry.tainted_by == (["history_summary"] if assistant_note else [])
    assert "decision_history_policy" not in FakeLoop.seen[-1]
    assert FakeLoop.seen[-1]["compact"] is body.compact


@pytest.mark.asyncio
async def test_run_agent_derives_the_decision_policy_with_history(monkeypatch):
    monkeypatch.setattr(routes, "ToolRegistry", FakeRegistry)
    monkeypatch.setattr(routes, "AgentLoop", FakeLoop)
    FakeLoop.seen.clear()
    service = SimpleNamespace(
        tools_authorized=True,
        agent_loop="auto",
        inference=SimpleNamespace(action=None),
        chat_tools=object(),
        skills=SimpleNamespace(catalog_for=lambda owner: []),
        profile="core",
        mcp_registry=None,
        context_archive=SimpleNamespace(put=None, get=None),
    )
    for messages, expected in ((HISTORY + [CURRENT], True), ([CURRENT], False)):
        body = routes.ChatInput.model_validate(
            {"messages": messages, "history_policy": {"mode": "token-budget"}}
        )
        options, _ = routes.chat_options(body, "owner", service)
        await routes.run_agent(body, "owner", service, options)
        assert ("decision_history_policy" in FakeLoop.seen[-1]) is expected
    LOGGER.info("test_context_routes_decision_policy_verified")
