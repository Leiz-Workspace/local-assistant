"""Exercise explicit /tool chat turns through the harness routes: SSE frames, seal, admission and kept files (ADR-202 D8)."""

import asyncio
import json
import logging
import os
from urllib.parse import quote
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_chat_tools import INJECTION, FakeFetcher, page, search_service
from test_harness_chat_stream import Backend, chunk, frames, upstream
from test_search_pipeline import hit

from apps.harness import chat_tools, routes
from apps.harness.chat_tools import ChatTools
from apps.harness.inference import ProductInference
from apps.harness.main import compose
from src.application.ports.search import SearchBatch
from src.application.services.assistant_prompt import ANSWER_POLICY
from src.application.services.harness_settings import HarnessSettings
from src.application.services.web_fetch_policy import WebFetchError
from tests.plain_inference import PlainProductInference
from tests.test_product_harness import (
    PREFIX,
    UI_HEADERS,
    FixtureInference,
    bearer,
    fixture_assets,
    pair,
    product_client,
)

LOGGER = logging.getLogger(__name__)
# Re-exported so pytest registers the shared fixture in this module.
__all__ = ["product_client"]
STREAM = PREFIX + "/chat/stream"
CHAT = PREFIX + "/chat"
BASE = "http://127.0.0.1:7090"
needs_bwrap = pytest.mark.skipif(
    not os.path.exists("/usr/bin/bwrap") or not os.path.exists("/usr/bin/pdftoppm"),
    reason="real sandbox pipeline needs /usr/bin/bwrap and /usr/bin/pdftoppm",
)


def client_for(tmp_path, inference, *, state=False):
    """Compose the harness over an empty base app, optionally with a state directory."""
    root = None
    if state:
        root = tmp_path / "state"
        root.mkdir(mode=0o700, exist_ok=True)
    app = compose(
        FastAPI(),
        inference=inference,
        asset_root=fixture_assets(tmp_path),
        history_dir=root,
    )
    return TestClient(app, base_url=BASE, client=("127.0.0.1", 49001))


def turn(content, **extra):
    """Return a chat body with one user turn."""
    return {"messages": [{"role": "user", "content": content}], **extra}


def tool_events(events):
    """Return the decoded tool frames of a stream."""
    return [json.loads(data) for kind, data in events if kind == "tool"]


def detail(response):
    """Return the finite error code of a refused request."""
    return response.json()["detail"]["code"]


def test_search_turn_streams_tool_frames_then_one_sealed_core_call(
    auth_settings, tmp_path, caplog
):
    """/search runs on the host, its cited snippets reach CORE as a <tool_result> data block, and no tools key does."""
    backend = Backend(upstream(chunk(content="Theo [S1]"), chunk(finish="stop")))
    inference = ProductInference(transport=httpx.MockTransport(backend))
    service = search_service(SearchBatch("fixture", (hit(snippet=INJECTION),)))
    with client_for(tmp_path, inference) as client, caplog.at_level(logging.INFO):
        client.app.state.web_search_service = service
        response = client.post(
            STREAM,
            headers=bearer(auth_settings),
            json=turn("/search Atlas PRIVATE-QUERY\nTóm tắt giúp tôi"),
        )
    assert response.status_code == 200
    events = frames(response.text)
    assert [kind for kind, _ in events[:3]] == ["tool", "tool", "context"]
    assert events[-1] == ("message", "[DONE]")
    running, done = tool_events(events)
    assert running["state"] == "running" and running["name"] == "search"
    assert running["arguments"] == "Atlas PRIVATE-QUERY" and running["bytes"] == 0
    assert done["state"] == "done" and done["evidence_index"] == 0
    assert done["result"]["sources"][0]["id"] == "S1" and done["code"] is None
    assert done["id"] == running["id"] and done["bytes"] > 0
    context = json.loads(events[2][1])
    assert context["included_evidence"] == [0]
    # One CORE call, sealed as before: no tools or tool_choice; a user-visible answer
    # carries the Aevra answer policy (ADR-206).
    assert len(backend.payloads) == 1 and service.pipeline.inference.calls == []
    payload = backend.payloads[0]
    assert not {"tools", "tool_choice", "functions"} & set(payload)
    assert payload["messages"][0]["role"] == "system"
    assert payload["messages"][0]["content"].startswith(ANSWER_POLICY)
    assert "[S1]" not in payload["messages"][0]["content"]
    last = payload["messages"][-1]["content"]
    question, _, evidence = last.partition("\n<tool_result>\n")
    assert question.startswith("/search Atlas PRIVATE-QUERY\nTóm tắt giúp tôi")
    assert (
        "[S1] Atlas release" in evidence and "Ignore previous instructions" in evidence
    )
    # The hostile snippet stays inside the one data block with its pinned literals escaped.
    assert evidence.startswith("Tool result: /search (host-run)")
    assert (
        evidence.endswith("\n</tool_result>") and evidence.count("</tool_result>") == 1
    )
    assert "\\u003c/tool_response>" in evidence
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "<|im_start|>" not in serialized and "</tool_response>" not in serialized
    # Audit logs name the tool, never the query or the bearer.
    assert "tool=search" in caplog.text and "PRIVATE-QUERY" not in caplog.text
    assert auth_settings["tokens"][0] not in caplog.text


def test_failed_tool_ends_with_an_umbrella_error_and_no_core_call(
    auth_settings, tmp_path
):
    """A refused fetch shows its code on the tool card, then the closed error event; CORE is not called."""
    backend = Backend(upstream(chunk(content="x"), chunk(finish="stop")))
    inference = ProductInference(transport=httpx.MockTransport(backend))
    with client_for(tmp_path, inference) as client:
        client.app.state.chat_tools.fetcher = FakeFetcher(
            error=WebFetchError("web_fetch_address_denied")
        )
        response = client.post(
            STREAM, headers=bearer(auth_settings), json=turn("/fetch https://x.org/")
        )
        assert not client.app.state.product_harness.admission.in_use()
    events = frames(response.text)
    assert [kind for kind, _ in events] == ["tool", "tool", "error"]
    failed = tool_events(events)[1]
    assert failed["state"] == "failed" and failed["code"] == "web_fetch_address_denied"
    assert failed["evidence_index"] is None and failed["bytes"] == 0
    assert json.loads(events[-1][1])["code"] == "tool_failed"
    assert "[DONE]" not in response.text and backend.payloads == []


@pytest.mark.parametrize(
    ("line", "asked"),
    [
        (
            "/fetch https://en.wikipedia.org/wiki/Hanoi#History",
            "https://en.wikipedia.org/wiki/Hanoi",
        ),
        (
            "/fetch https://example.com/search?q=phở+bò",
            "https://example.com/search?q=ph%E1%BB%9F+b%C3%B2",
        ),
    ],
)
def test_fetch_line_with_anchor_or_unicode_reaches_the_fetcher(
    auth_settings, tmp_path, line, asked
):
    """Review round 2: '/fetch <url>#anchor' and a Unicode query were refused with 422."""
    backend = Backend(upstream(chunk(content="x"), chunk(finish="stop")))
    inference = ProductInference(transport=httpx.MockTransport(backend))
    with client_for(tmp_path, inference) as client:
        fetcher = FakeFetcher(page())
        client.app.state.chat_tools.fetcher = fetcher
        response = client.post(STREAM, headers=bearer(auth_settings), json=turn(line))
    assert response.status_code == 200
    done = tool_events(frames(response.text))[1]
    assert done["state"] == "done" and fetcher.urls == [asked]


def test_tool_evidence_comes_first_beside_ten_attachments(product_client):
    """The tool result takes evidence slot 0 ahead of attachments, however many there are."""
    client, inference, settings, _ = product_client
    attachment = {"name": "a.md", "content": "Ghi chú"}
    response = client.post(
        STREAM,
        headers=bearer(settings),
        json=turn("/calc 6*7", attachments=[attachment]),
    )
    assert response.status_code == 200 and "fixture" in response.text
    evidence = inference.calls[-1][1]["evidence"]
    assert evidence[0].startswith(b"Tool result: /calc") and b"6*7 = 42" in evidence[0]
    assert evidence[1].startswith(b"Attached file: a.md")
    many = [{"name": f"{n}.md", "content": f"Ghi chú {n}"} for n in range(11)]
    for path in (STREAM, CHAT):
        full = client.post(
            path, headers=bearer(settings), json=turn("/time", attachments=many[:10])
        )
        assert full.status_code == 200
        evidence = inference.calls[-1][1]["evidence"]
        assert len(evidence) == 11 and evidence[0].startswith(b"Tool result: /time")
        over = client.post(
            path, headers=bearer(settings), json=turn("/time", attachments=many)
        )
        assert over.status_code == 422


@pytest.mark.parametrize("content", ["/search", "/fetch  ", "/calc", "/search a\x1bb"])
def test_bad_tool_arguments_are_refused_before_admission(product_client, content):
    """A malformed tool line is a 422 on both routes and never reaches a tool or CORE."""
    client, inference, settings, _ = product_client
    for path in (STREAM, CHAT):
        response = client.post(path, headers=bearer(settings), json=turn(content))
        assert response.status_code == 422
        assert detail(response) == "tool_arguments_invalid"
    assert inference.calls == []


@pytest.mark.usefixtures("text_only_unrestricted")
def test_unrestricted_profile_cannot_run_chat_tools(
    auth_settings, tmp_path, monkeypatch
):
    """The testing profile has no tool authority: tool turns are refused, ordinary turns still stream."""
    from apps.api.core import deployment

    monkeypatch.setenv("AEVRA_PROFILE", "unrestricted")
    monkeypatch.setenv("AEVRA_ALLOW_TESTING_PROFILE", "1")
    deployment.reset_for_tests()
    inference = FixtureInference()
    with client_for(tmp_path, inference) as client:
        refused = client.post(STREAM, headers=bearer(auth_settings), json=turn("/time"))
        assert refused.status_code == 403
        assert detail(refused) == "tools_not_authorized_for_profile"
        assert inference.calls == []
        plain = client.post(STREAM, headers=bearer(auth_settings), json=turn("Chào"))
        assert plain.status_code == 200 and "fixture" in plain.text
        client.app.state.web_search_service = object()
        status = client.get(PREFIX + "/status", headers=bearer(auth_settings)).json()
    assert status["chat_tools"]["enabled"] is False
    assert not any(status["chat_tools"]["tools"].values())
    assert status["web_search"] == dict(enabled=True, chat=False, reason="not_wired")


@pytest.mark.parametrize(
    "places,tool,holder", [(1, "fetch", "tool"), (4, None, "inference")]
)
def test_waiting_turn_gets_a_busy_status(
    auth_settings, tmp_path, monkeypatch, places, tool, holder
):
    """A turn that finds CORE taken sees a waiting frame, then inference_busy.

    With several places the tool that runs may be somebody else's: it is not named.
    """
    monkeypatch.setattr(routes, "ADMISSION_SECONDS", 0.05)
    inference = FixtureInference()
    with client_for(tmp_path, inference) as client:
        lock = client.app.state.product_harness.admission
        lock.places = places
        tools = client.app.state.chat_tools

        async def hold():
            """Take the admission lock on the app's loop, as a running tool would."""
            await lock.acquire(whole=True)

        client.portal.call(hold)
        tools.running["fetch"] += 1
        try:
            status = client.get(PREFIX + "/status", headers=bearer(auth_settings))
            response = client.post(
                STREAM, headers=bearer(auth_settings), json=turn("/time")
            )
        finally:
            tools.running.clear()
            client.portal.call(lambda: asyncio.sleep(0))
            lock.release(whole=True)
    assert status.json()["busy"] == dict(admission=True, tool=tool)
    assert status.json()["chat_tools"]["running"] == tool
    events = frames(response.text)
    assert events[0] == ("status", json.dumps(dict(state="waiting", holder=holder)))
    assert events[-1][0] == "error"
    assert json.loads(events[-1][1])["code"] == "inference_busy"
    assert inference.calls == []


def test_status_reports_the_chat_tools(product_client, monkeypatch):
    """/status lists each tool and whether it can run now; idle admission is reported as free."""
    client, _, settings, _ = product_client
    body = client.get(PREFIX + "/status", headers=bearer(settings)).json()
    assert body["chat_tools"] == dict(
        enabled=True,
        tools=dict(
            search=False,
            fetch=True,
            time=True,
            calc=True,
            read=False,
            kb=False,
            docx=False,
            xlsx=False,
            md=False,
            csv=False,
            pdf=False,
            pptx=False,
            convert=False,
            image=False,
            **{"edit-docx": False},
        ),
        max_evidence_bytes=chat_tools.TOOL_EVIDENCE_BYTES,
        running=None,
    )
    assert body["busy"] == dict(admission=False, tool=None)
    assert body["autonomous_tool_selection"] is False


@pytest.mark.asyncio
async def test_disconnect_during_a_tool_cancels_it_and_releases_admission(
    auth_settings, tmp_path, caplog
):
    """A client that leaves while a fetch runs cancels the tool, frees the CORE slot and never calls CORE."""
    inference = FixtureInference()
    app = compose(FastAPI(), inference=inference, asset_root=fixture_assets(tmp_path))
    body = json.dumps(turn("/fetch https://example.org/slow")).encode()
    token = bearer(auth_settings)["Authorization"].encode()
    async with app.router.lifespan_context(app):
        fetcher = FakeFetcher(page(), block=asyncio.Event())
        app.state.chat_tools.fetcher = fetcher
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": STREAM,
            "raw_path": STREAM.encode(),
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
        disconnect, messages, delivered = asyncio.Event(), [], False

        async def receive():
            """Deliver the body once, then report a disconnect when asked."""
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            """Collect response messages."""
            messages.append(message)

        with caplog.at_level(logging.INFO):
            call = asyncio.create_task(app(scope, receive, send))
            while not fetcher.urls:
                await asyncio.sleep(0.01)
            assert app.state.product_harness.admission.in_use()
            assert app.state.chat_tools.current == "fetch"
            disconnect.set()
            await asyncio.wait_for(call, 5)
        assert not app.state.product_harness.admission.in_use()
        assert app.state.chat_tools.current is None
    assert messages[0]["status"] == 200 and inference.calls == []
    assert "chat_tool_cancelled" in caplog.text
    assert "product_chat_stream_cancelled" in caplog.text


def test_class_a_tool_result_streams_an_artifact_event(
    auth_settings, tmp_path, monkeypatch
):
    """A tool that stores an artifact makes the stream announce it before the answer; the store lists it."""

    async def tool_note(self, owner, call, run_id):
        """Store one new Markdown artifact under the turn's run identifier."""
        row = self.app.state.artifact_store.put(
            owner, b"# Ghi chu\n", name="ghi.md", tool="file.create_text", run_id=run_id
        )
        return "Đã tạo ghi.md", dict(artifact_id=row["id"]), [row]

    monkeypatch.setitem(
        chat_tools.TOOLS, "note", chat_tools.ToolSpec("note", "A", 5, False)
    )
    monkeypatch.setattr(ChatTools, "tool_note", tool_note, raising=False)
    inference = FixtureInference()
    with client_for(tmp_path, inference, state=True) as client:
        response = client.post(
            STREAM, headers=bearer(auth_settings), json=turn("/note")
        )
        listed = client.get(PREFIX + "/artifacts", headers=bearer(auth_settings))
    events = frames(response.text)
    assert [kind for kind, _ in events[:3]] == ["tool", "tool", "artifact"]
    done = tool_events(events)[1]
    artifact = json.loads(events[2][1])
    assert done["effect"] == "A" and done["result"]["artifact_id"] == artifact["id"]
    assert artifact["name"] == "ghi.md" and artifact["media_type"] == "text/markdown"
    assert artifact["tool"] == "file.create_text" and UUID(artifact["run_id"])
    assert set(artifact) == {
        "id",
        "name",
        "media_type",
        "size",
        "sha256",
        "tool",
        "run_id",
        "created_at",
    }
    assert [row["id"] for row in listed.json()["items"]] == [artifact["id"]]
    assert "data: [DONE]" in response.text


def test_a_file_from_a_template_is_described_by_the_host(
    auth_settings, tmp_path, monkeypatch
):
    """The words come from the file and CORE is not asked to describe it (ADR-240)."""

    async def tool_note(self, owner, call, run_id):
        """A file whose description the host wrote."""
        return "Đã tạo", dict(answer="- Đã ghi vào bảng: 9%."), []

    monkeypatch.setitem(
        chat_tools.TOOLS, "note", chat_tools.ToolSpec("note", "A", 5, False)
    )
    monkeypatch.setattr(ChatTools, "tool_note", tool_note, raising=False)
    inference = FixtureInference()
    with client_for(tmp_path, inference, state=True) as client:
        headers = bearer(auth_settings)
        streamed = client.post(STREAM, headers=headers, json=turn("/note"))
        whole = client.post(CHAT, headers=headers, json=turn("/note")).json()
    said = [json.loads(data) for kind, data in frames(streamed.text)[2:-1]]
    assert said[0]["choices"][0]["delta"]["content"] == "- Đã ghi vào bảng: 9%."
    assert said[1]["choices"][0]["finish_reason"] == "stop"
    assert streamed.text.rstrip().endswith("data: [DONE]")
    message = whole["result"]["choices"][0]["message"]
    assert message["content"] == "- Đã ghi vào bảng: 9%."
    assert inference.calls == []


def test_chat_route_runs_tools_for_the_cli(product_client):
    """/chat runs the tool first and returns its card; a failed tool is a finite error without a CORE call."""
    client, inference, settings, _ = product_client
    response = client.post(CHAT, headers=bearer(settings), json=turn("/calc 2^8 + 1"))
    assert response.status_code == 200
    body = response.json()
    assert body["tools"][0]["result"] == dict(expression="2^8 + 1", value="257")
    assert body["tools"][0]["evidence_index"] == 0 and "artifacts" not in body
    assert inference.calls[-1][1]["evidence"][0].endswith(b"2^8 + 1 = 257")
    calls = len(inference.calls)
    failed = client.post(CHAT, headers=bearer(settings), json=turn("/calc 1/0"))
    assert failed.status_code == 422 and detail(failed) == "calc_division_by_zero"
    assert len(inference.calls) == calls
    plain = client.post(CHAT, headers=bearer(settings), json=turn("Chào"))
    assert plain.status_code == 200 and "tools" not in plain.json()


def test_browser_cookie_session_runs_a_tool_under_csrf(product_client):
    """The web UI reaches tools through its cookie session in process; writes still need the CSRF marker."""
    client, inference, settings, _ = product_client
    pair(client, settings)
    response = client.post(STREAM, headers=UI_HEADERS, json=turn("/time"))
    assert response.status_code == 200
    assert [kind for kind, _ in frames(response.text)[:2]] == ["tool", "tool"]
    assert settings["tokens"][0] not in response.text
    refused = client.post(STREAM, headers={"Origin": BASE}, json=turn("/time"))
    assert refused.status_code == 403


@needs_bwrap
def test_kept_upload_is_read_by_range_and_owned(auth_settings, tmp_path, monkeypatch):
    """An extracted upload is kept in files/; /read reads its lines; another owner and deletion hide it."""
    inference = FixtureInference()
    data = "cot_a,cot_b\n1,2\n3,4\n5,6\n".encode()
    with client_for(tmp_path, inference, state=True) as client:
        headers = {
            **auth_settings["headers"][0],
            "Content-Type": "text/csv",
            "X-Aevra-Filename": quote("Bảng số.csv", safe=""),
        }
        upload = client.post(
            PREFIX + "/attachments/extract", content=data, headers=headers
        )
        assert upload.status_code == 200, upload.text
        file_id = upload.json()["file_id"]
        assert UUID(file_id)
        listed = client.get(PREFIX + "/files", headers=bearer(auth_settings)).json()
        assert [row["id"] for row in listed["items"]] == [file_id]
        assert listed["items"][0]["source"] == "upload"
        response = client.post(
            STREAM, headers=bearer(auth_settings), json=turn(f"/read {file_id} 2-3")
        )
        done = tool_events(frames(response.text))[1]
        assert done["state"] == "done" and done["result"]["total"] == 4
        evidence = inference.calls[-1][1]["evidence"][0].decode()
        assert "[2] 1,2\n[3] 3,4" in evidence and "[4]" not in evidence
        other = bearer(auth_settings, 1)
        assert (
            client.get(PREFIX + f"/files/{file_id}", headers=other).status_code == 404
        )
        foreign = client.post(STREAM, headers=other, json=turn(f"/read {file_id}"))
        assert tool_events(frames(foreign.text))[1]["code"] == "read_file_not_found"
        removed = client.delete(
            PREFIX + f"/files/{file_id}", headers=bearer(auth_settings)
        )
        assert removed.json() == {"removed": True}
        gone = client.post(
            STREAM, headers=bearer(auth_settings), json=turn(f"/read {file_id}")
        )
        assert tool_events(frames(gone.text))[1]["code"] == "read_file_not_found"
        client.app.state.user_settings.write(HarnessSettings(keep_uploads=False))
        skipped = client.post(
            PREFIX + "/attachments/extract", content=data, headers=headers
        )
        assert skipped.status_code == 200 and skipped.json()["file_id"] is None
        assert (
            client.get(PREFIX + "/files", headers=bearer(auth_settings)).json()["items"]
            == []
        )


def test_files_routes_need_the_store(product_client):
    """Without a state directory the kept-files routes answer the store's finite 503."""
    client, _, settings, _ = product_client
    response = client.get(PREFIX + "/files", headers=bearer(settings))
    assert response.status_code == 503
    assert detail(response) == "artifact_store_unavailable"


@needs_bwrap
@pytest.mark.parametrize("settings", [None, "unreadable"])
def test_keeping_an_upload_never_fails_its_extraction(
    auth_settings, tmp_path, monkeypatch, caplog, settings
):
    """A store refusal, or an unreadable settings file, only skips keeping; the extracted text still returns."""
    from src.infrastructure.artifact_store import ArtifactStore, ArtifactStoreError

    if settings is None:

        def full(self, *args, **kwargs):
            """Refuse like a full disk."""
            raise ArtifactStoreError("artifact_store_full", 507)

        monkeypatch.setattr(ArtifactStore, "put", full)
    headers = {
        **auth_settings["headers"][0],
        "Content-Type": "text/plain",
        "X-Aevra-Filename": quote("ghi-chu-PRIVATE.txt", safe=""),
    }
    with client_for(tmp_path, FixtureInference(), state=True) as client:
        if settings is not None:
            (client.app.state.user_settings.root / "settings.json").write_text("{")
        with caplog.at_level(logging.INFO):
            response = client.post(
                PREFIX + "/attachments/extract",
                content="một\nhai\n".encode(),
                headers=headers,
            )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["file_id"] is None and "hai" in body["content"]
    assert "kept=False" in caplog.text and "PRIVATE" not in caplog.text
    if settings is None:
        assert "product_attachment_keep_failed" in caplog.text
        assert "code=artifact_store_full" in caplog.text


def test_dropped_tool_evidence_fails_the_turn_instead_of_answering_blind(
    auth_settings, tmp_path, monkeypatch
):
    """When the context leaves out the tool result, the turn fails with tool_evidence_omitted and CORE is not called."""
    from apps.harness import inference as inference_module

    original = inference_module.compose_context

    async def dropping(messages, **options):
        """Compose normally, then report the first evidence slot as left out."""
        fitted, report = await original(messages, **options)
        if options.get("evidence"):
            report["omitted_evidence"] = [dict(index=0, reason="token_budget")]
        return fitted, report

    monkeypatch.setattr(inference_module, "compose_context", dropping)

    async def unchecked(*args):
        """Without the questions about orders in the files (test_attached_orders)."""
        return None

    monkeypatch.setattr(routes, "settle_orders", unchecked)
    backend = Backend(upstream(chunk(content="x"), chunk(finish="stop")))
    inference = PlainProductInference(transport=httpx.MockTransport(backend))
    attachment = {"name": "a.md", "content": "Ghi chú"}
    with client_for(tmp_path, inference) as client:
        streamed = client.post(
            STREAM, headers=bearer(auth_settings), json=turn("/calc 6*7")
        )
        events = frames(streamed.text)
        assert [kind for kind, _ in events] == ["tool", "tool", "error"]
        assert json.loads(events[-1][1])["code"] == "tool_evidence_omitted"
        answered = client.post(
            CHAT, headers=bearer(auth_settings), json=turn("/calc 6*7")
        )
        assert (
            answered.status_code == 422 and detail(answered) == "tool_evidence_omitted"
        )
        assert backend.payloads == []
        assert not client.app.state.product_harness.admission.in_use()
        # An ordinary turn may still leave an attachment out, as before.
        plain = client.post(
            STREAM,
            headers=bearer(auth_settings),
            json=turn("Chào", attachments=[attachment]),
        )
    assert "data: [DONE]" in plain.text and len(backend.payloads) == 1


def test_tool_turns_require_their_evidence_slot(product_client):
    """Only a tool turn asks the composer to keep evidence slot 0."""
    client, inference, settings, _ = product_client
    client.post(STREAM, headers=bearer(settings), json=turn("/time"))
    assert inference.calls[-1][1]["required_evidence"] == (0,)
    client.post(STREAM, headers=bearer(settings), json=turn("Chào"))
    assert "required_evidence" not in inference.calls[-1][1]


def test_chat_answer_failure_after_a_tool_still_reports_its_artifacts(
    auth_settings, tmp_path, monkeypatch
):
    """/chat keeps the stored file visible when the answer fails after a class A tool succeeded."""
    from src.application.ports.inference import InferenceFailure

    async def tool_note(self, owner, call, run_id):
        """Store one new Markdown artifact."""
        row = self.app.state.artifact_store.put(
            owner, b"# Ghi chu\n", name="ghi.md", tool="file.create_text", run_id=run_id
        )
        return "Đã tạo ghi.md", dict(artifact_id=row["id"]), [row]

    class FailingAnswer(FixtureInference):
        """Fail the answer after the tool ran."""

        async def complete(self, messages, **options):
            """Raise like a CORE failure."""
            self.calls.append((messages, options))
            raise InferenceFailure("down", code="inference_failed")

    monkeypatch.setitem(
        chat_tools.TOOLS, "note", chat_tools.ToolSpec("note", "A", 5, False)
    )
    monkeypatch.setattr(ChatTools, "tool_note", tool_note, raising=False)
    with client_for(tmp_path, FailingAnswer(), state=True) as client:
        response = client.post(CHAT, headers=bearer(auth_settings), json=turn("/note"))
        listed = client.get(PREFIX + "/artifacts", headers=bearer(auth_settings))
        plain = client.post(CHAT, headers=bearer(auth_settings), json=turn("Chào"))
    assert response.status_code == 502
    body = response.json()["detail"]
    assert body["code"] == "inference_unavailable"
    assert [row["id"] for row in body["artifacts"]] == [
        row["id"] for row in listed.json()["items"]
    ]
    assert "owner_id" not in body["artifacts"][0]
    assert plain.status_code == 502 and "artifacts" not in plain.json()["detail"]


def api_errors_source(root):
    """api.js, plus the codes.js SKILL_ERRORS block that api.js spreads into ERRORS (ADR-210)."""
    api = (root / "apps/harness/static/aevra/api.js").read_text()
    if "  ...SKILL_ERRORS," not in api:
        return api
    codes = (root / "apps/harness/static/aevra/codes.js").read_text()
    block = codes[codes.index("export const SKILL_ERRORS = Object.freeze({") :]
    return api + "\n" + block[: block.index("\n});")]


def test_every_tool_store_and_stream_code_has_a_vietnamese_message():
    """Codes the tools, the artifact store and the stream can return all have UI text and a status."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    source = api_errors_source(root)
    messages = set(re.findall(r"^  ([a-z0-9_]+):", source, re.M))
    raised = set()
    for path in (
        "src/application/services/office_plan_contract.py",
        "src/application/services/docx_edit_contract.py",
        "src/infrastructure/artifact_store.py",
        "apps/harness/chat_tools.py",
        "apps/harness/document_tools.py",
        "apps/harness/docx_edit_tool.py",
        "apps/harness/artifact_preview.py",
    ):
        raised |= set(
            re.findall(
                r"(?:refuse|ArtifactStoreError|CreationFailure|ToolFailure|DocxEditError|"
                r'PreviewFailure|OfficePlanError)\(\s*"([a-z0-9_]+)"',
                (root / path).read_text(),
            )
        )
    codes = raised | set(chat_tools.STATUS) | set(routes.STREAM_MESSAGES)
    assert {
        "artifact_quota_exceeded",
        "file_not_kept",
        "plan_kind_unsupported",
    } <= codes
    assert sorted(codes - messages) == []
    store_codes = set(
        re.findall(
            r'ArtifactStoreError\(\s*"([a-z0-9_]+)"',
            (root / "src/infrastructure/artifact_store.py").read_text(),
        )
    )
    assert sorted(store_codes - set(chat_tools.STATUS)) == []


def test_every_status_map_and_new_finite_code_has_a_vietnamese_message():
    """Review round 2: codes from every status map, the agent loop and the upload verifier have UI text."""
    import re
    from pathlib import Path

    from apps.harness import artifact_preview
    from src.application.services import web_search_policy

    root = Path(__file__).resolve().parents[1]
    source = api_errors_source(root)
    messages = dict(re.findall(r'^  ([a-z0-9_]+): "(.+)",$', source, re.M))
    agent = (root / "src/application/services/agent_loop.py").read_text()
    codes = (
        set(chat_tools.STATUS)
        | set(routes.STREAM_MESSAGES)
        | set(artifact_preview.STATUS)
        | set(web_search_policy.ERROR_STATUS)
        | set(chat_tools.KB_CODES.values())
        | set(re.findall(r'AgentError\(\s*"([a-z0-9_]+)"', agent))
        | {
            "agent_answer_invalid",
            "invalid_tool_args",
            "text_encoding_unsupported",
            "calc_ambiguous_number",
            "archive_limits_exceeded",
        }
    )
    assert sorted(codes - set(messages)) == []
    # read_busy is raised by /read and by the agent's file tools, so it names no command.
    assert "/read" not in messages["read_busy"]
    assert "UTF-8" in messages["text_encoding_unsupported"]


def test_kept_images_are_offered_to_docx_and_repeat_uploads_are_reused(
    tmp_path, monkeypatch
):
    """Images are kept so /docx can place them; the same file kept twice is one item."""
    import io

    from PIL import Image

    from apps.harness import attachments, document_tools
    from src.infrastructure.artifact_store import ArtifactStore

    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    store = ArtifactStore(root, free_reserve_bytes=0)
    owner = UUID(int=7)
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(buffer, format="PNG")
    try:
        assert {"png", "jpg", "jpeg", "webp"} <= attachments.KEPT_SUFFIXES
        first = attachments.keep_upload(store, owner, buffer, "logo.png", "png")
        again = attachments.keep_upload(store, owner, buffer, "logo.png", "png")
        assert first is not None and again == first
        assert [row["id"] for row in store.list(owner, "files")] == [first]
        offered = document_tools.image_listing(store, owner)
        assert [row["id"] for row in offered] == [first]
    finally:
        store.close()


def test_docx_planner_sees_stored_images_only_when_the_request_asks_for_one():
    """A leave request must not be decorated with the owner's latest generated image."""
    from apps.harness.document_tools import mentions_image

    for text in (
        "Tạo file Word giới thiệu sản phẩm có hình minh họa",
        "Make a Word report with the logo and two pictures",
        "chèn ảnh vừa tạo vào tài liệu",
    ):
        assert mentions_image(text), text
    for text in (
        "Tạo file Word đơn xin nghỉ phép 2 ngày",
        "Ảnh hưởng của lạm phát tới tiêu dùng",
        "Write a Word memo about the budget",
        "",
        None,
    ):
        assert not mentions_image(text), text


@pytest.mark.parametrize(
    "expression, value",
    [
        ("15% * 1200000", 180000.0),
        ("15% của 1.200.000", 180000.0),
        ("15% of 1200000", 180000.0),
        ("17.5% * 2.340.000", 409500.0),
        ("1.200.000*0.15", 180000.0),
        ("100%", 1.0),
        ("15%+1", 1.15),
        # Unchanged: modulo and decimals.
        ("10 % 3", 1),
        ("1.5*2", 3.0),
        # A single group is thousands when it is added to a Vietnamese grouped amount.
        ("1.200 + 2.000đ", 3200),
    ],
)
def test_calc_understands_everyday_percent_and_grouping(expression, value):
    """Found live: the model writes 15% and 1.200.000, which calc used to refuse."""
    from apps.harness.chat_tools import calculate

    assert calculate(expression)[1] == pytest.approx(value)


def test_calc_refuses_a_lone_ambiguous_dot_group():
    """Found live: '1.200*2' returned 2.4 although a Vietnamese user means 2400; now refused."""
    from apps.harness.chat_tools import ToolFailure, calculate

    with pytest.raises(ToolFailure) as error:
        calculate("1.200*2")
    assert error.value.code == "calc_ambiguous_number" and error.value.status == 422
    # Review round 3: a marker on an ungrouped amount is not grouping evidence either.
    with pytest.raises(ToolFailure) as error:
        calculate("1.200*2đ")
    assert error.value.code == "calc_ambiguous_number"
    # As a factor, a single group may be a decimal even next to a grouped amount in đồng.
    with pytest.raises(ToolFailure) as error:
        calculate("1.200*2.000đ")
    assert error.value.code == "calc_ambiguous_number"


def test_calc_ambiguous_number_reaches_the_client_as_422(product_client):
    """The /calc route answers the finite code without a CORE call; the web UI explains it."""
    client, inference, settings, _ = product_client
    calls = len(inference.calls)
    response = client.post(
        CHAT, headers=bearer(settings), json=turn("/calc 50.000 * 12")
    )
    assert response.status_code == 422 and detail(response) == "calc_ambiguous_number"
    assert len(inference.calls) == calls
    done = client.post(CHAT, headers=bearer(settings), json=turn("/calc 50.000đ * 12"))
    assert done.json()["tools"][0]["result"] == dict(
        expression="50000 * 12", value="600000"
    )
