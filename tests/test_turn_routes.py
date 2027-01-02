"""Kept turns over the real app: its routes, a page that leaves, a new start of the app (ADR-259)."""

import asyncio
import contextlib
import json
import sys
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from apps.cli import main as cli
from apps.harness import browser, chat_tools, document_tools
from apps.harness.core_pool import CHAT, COUNT, HEALTH, CoreTransport
from apps.harness.inference import ProductInference
from src.application.ports.search import SearchHit
from src.infrastructure import office_create
from src.infrastructure.turn_store import TurnStoreError
from tests import test_agent_create_tools as agent_tools
from tests.test_agent_create_tools import agent_client, call as tool_call
from tests.test_answers_with_files import filled
from tests.test_connector_actions import actions_client, docs_google
from tests.test_harness_chat_stream import frames
from tests.test_o3_loop import core  # noqa: F401
from tests.test_product_harness import (
    PREFIX,
    UI_HEADERS,
    bearer,
    fixture_assets,
    pair,
)
from tests.test_turn_record_replay import (
    ANSWER,
    OWN_QUESTION,
    STEPS,
    TEXT,
    NoNetwork,
)

BASE = "http://127.0.0.1:7090"


class Call:
    """One request of a page over raw ASGI, whose answer is read while it comes."""

    def __init__(self, app, method, path, cookie, account=None, body=None):
        self.leave, self.messages, given = asyncio.Event(), [], []
        raw = b"" if body is None else json.dumps(body).encode()
        headers = {
            "host": "127.0.0.1:7090",
            "origin": BASE,
            "x-harness-ui": "1",
            "cookie": f"{browser.COOKIE}={cookie}",
            "content-length": str(len(raw)),
        }
        if body is not None:
            headers["content-type"] = "application/json"
        if account is not None:
            headers["aevra-turn"] = str(account)
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(key.encode(), val.encode()) for key, val in headers.items()],
            "client": ("127.0.0.1", 49001),
            "server": ("127.0.0.1", 7090),
        }

        async def receive():
            if not given:
                given.append(True)
                return {"type": "http.request", "body": raw, "more_body": False}
            await self.leave.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            self.messages.append(message)

        self.task = asyncio.create_task(app(scope, receive, send))

    @property
    def text(self):
        return b"".join(row.get("body", b"") for row in self.messages).decode()

    @property
    def shown(self):
        """The frames but those that only tell of a wait."""
        return [row for row in frames(self.text) if row[0] != "status"]

    async def reply(self):
        """(status, the JSON body) of a request that ends."""
        await self.task
        return self.messages[0]["status"], json.loads(self.text)

    async def close(self):
        self.leave.set()
        await self.task


class Live:
    """The composed app over one state folder, with a scripted CORE; each ``app()`` is a start."""

    def __init__(self, folder, monkeypatch, owner, digest):
        self.folder, self.patch = folder, monkeypatch
        self.owner, self.digest = owner, digest
        self.ran, self.asked = [], []
        # A question whose text holds this waits for ``gate``.
        self.hold, self.gate, self.well = None, asyncio.Event(), True
        self.turn_id, self.chat_id = str(uuid4()), str(uuid4())

    async def core(self, request):
        if request.url.path == HEALTH:
            return httpx.Response(200 if self.well else 503)
        if request.url.path == COUNT:
            return httpx.Response(200, json={"input_tokens": 100})
        if request.url.path != CHAT:
            return httpx.Response(404)
        sent = json.loads(request.content)
        said = json.dumps(sent["messages"], ensure_ascii=False)
        if form := sent.get("response_format"):
            schema = form.get("schema") or form["json_schema"]["schema"]
            self.asked.append("question")
            if self.hold and self.hold in said:
                await self.gate.wait()
            content = json.dumps(filled(schema, {"own": "thép"}))
            item = {"finish_reason": "stop", "message": {"content": content}}
        else:
            done = sum(message["role"] == "tool" for message in sent["messages"])
            self.asked.append(f"step-{done}")
            if self.hold == f"step-{done}":
                await self.gate.wait()
            item = STEPS[done]
        if not self.well:
            raise httpx.ReadError("gone", request=request)
        return httpx.Response(200, json={"choices": [item]})

    async def snippets(self, owner, query, *, wait):
        self.ran.append("search")
        hit = SearchHit("Giá thép", "https://thep.example/gia", "15.200 đồng")
        return {"query": query, "hits": [hit]}

    async def create_document(self, tools, owner, call, run_id):
        self.ran.append("docx")
        question = [{"role": "user", "content": f"Viết {call.argument}"}]
        row = tools.app.state.artifact_store.put(
            owner,
            b"PK docx",
            name="bao-cao-tuan.docx",
            kind="artifacts",
            source="tool",
            tool="doc.create_docx",
            run_id=run_id,
        )
        await document_tools.planner(tools).plan(question, schema=OWN_QUESTION)
        made = dict(artifact_id=row["id"], name=row["name"])
        return f'Host đã tạo tệp "{row["name"]}".', made, [row]

    @contextlib.asynccontextmanager
    async def app(self):
        client, _ = agent_client(self.folder, self.patch, [])
        app = client.app
        # CORE is there before the app takes anything up, as in the real one.
        pool = CoreTransport(inner=httpx.MockTransport(self.core))
        inference = ProductInference(transport=pool)
        self.patch.setattr(agent_tools.AgentInference, "transport", pool, raising=False)
        self.patch.setattr(
            agent_tools.AgentInference,
            "__getattribute__",
            lambda _, name: getattr(inference, name),
        )
        async with app.router.lifespan_context(app):
            app.state.web_search_service = SimpleNamespace(snippets=self.snippets)
            self.cookie = app.state.browser_sessions.create_session(
                self.owner, self.digest
            )
            self.state = app.state
            self.running = app
            yield app

    def get(self, path, account=True):
        return self.call("GET", path, account)

    def post(self, path, body=None, account=True):
        return self.call("POST", path, account, body)

    def call(self, method, path, account, body=None):
        account = self.owner if account is True else account
        return Call(self.running, method, PREFIX + path, self.cookie, account, body)

    def ask(self, account=True, **more):
        body = {
            "preset": "fast",
            "messages": [{"role": "user", "content": TEXT}],
            "turn_id": self.turn_id,
            "conversation_id": self.chat_id,
            **more,
        }
        return self.post("/chat/stream", body, account)

    async def listed(self):
        status, body = await self.get("/turns", account=None).reply()
        assert status == 200 and body["account"] == str(self.owner)
        return body["turns"]

    def files(self):
        return [
            row["name"]
            for row in self.state.artifact_store.list(self.owner, "artifacts")
        ]

    def on_disk(self):
        folder = self.folder / "state-turns"
        return [path.suffix for path in folder.rglob("*") if path.is_file()]


@pytest.fixture
def live(core, auth_settings, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr("apps.harness.turn_runs.PAUSE_SECONDS", 0.01)
    monkeypatch.setattr(chat_tools, "BoundedWebFetcher", NoNetwork)
    monkeypatch.setattr(office_create, "ready", lambda kind: True)
    assets = fixture_assets(tmp_path)
    monkeypatch.setattr(agent_tools, "fixture_assets", lambda folder: assets)
    principals = json.loads(auth_settings["path"].read_text())["principals"]
    live = Live(
        tmp_path,
        monkeypatch,
        auth_settings["principals"][0],
        principals[0]["token_sha256"],
    )
    monkeypatch.setattr(document_tools, "create_document", live.create_document)
    return live


async def until(check):
    async with asyncio.timeout(60):
        while not check():
            await asyncio.sleep(0.005)


def said(call):
    """The answer as the page builds it since the last ``begin``."""
    text = ""
    for name, data in call.shown:
        if name == "turn":
            text = ""
        elif name == "message" and data != "[DONE]":
            text += json.loads(data)["choices"][0].get("delta", {}).get("content", "")
    return text


@pytest.mark.asyncio
async def test_a_turn_survives_its_page_and_a_new_start_of_the_app(live):
    """It is stopped inside the tool that makes the file, right after the file was stored."""
    live.hold = "Viết "
    async with live.app():
        status = await live.get("/status", account=None).reply()
        assert status[1]["durable_resume"] is True
        page = live.ask()
        await until(lambda: live.ran == ["search", "docx"])
        await until(lambda: '"doc.create_docx"' in page.text)
        begin = page.shown[0]
        assert begin[0] == "turn"
        assert json.loads(begin[1]) == {
            "state": "begin",
            "saved": True,
            "account": str(live.owner),
        }
        await page.close()
        assert await live.listed() == [
            {
                "turn_id": live.turn_id,
                "conversation_id": live.chat_id,
                "state": "running",
            }
        ]
        before = list(live.asked)
        assert live.files() == ["bao-cao-tuan.docx"]
    assert live.on_disk() == [".jsonl"]
    live.hold = None
    live.asked.clear()
    live.ran.clear()
    async with live.app():
        # The answer that was being made is removed before anybody is served.
        page = live.get(f"/turns/{live.turn_id}/stream")
        await page.task
        assert page.messages[0]["status"] == 200
        assert said(page).strip().startswith(ANSWER.split(" [S1]")[0])
        assert page.shown[-1] == ("message", "[DONE]")
        # Only what was not finished is done again.
        assert live.ran == ["docx"] and "step-0" in before
        assert [item for item in live.asked if item.startswith("step")] == ["step-3"]
        assert live.files() == ["bao-cao-tuan.docx"]
        assert sum(name == "artifact" for name, _ in page.shown) == 1
        assert live.on_disk() == [".done"]
        reply = await live.post(f"/turns/{live.turn_id}/received").reply()
        assert reply == (200, {"received": True})
        assert (await live.listed())[0]["state"] == "finished"
        reply = await live.post("/turns/forget", {"all": True}).reply()
        assert reply == (200, {"forgotten": 1})
        assert await live.listed() == [] and live.on_disk() == []


@pytest.mark.asyncio
async def test_core_goes_and_comes_back_while_the_page_looks_on(live):
    live.hold = "step-2"
    async with live.app():
        page = live.ask()
        await until(lambda: "step-2" in live.asked)
        live.well = False
        live.gate.set()
        await until(lambda: live.state.turns.turns and '"core"' in page.text)
        admission = live.state.product_harness.admission
        assert admission.taken == 0
        live.well = True
        await page.task
        assert sum(name == "turn" for name, _ in page.shown) == 2
        assert page.shown[-1] == ("message", "[DONE]")
        assert live.ran == ["search", "docx"] and live.files() == ["bao-cao-tuan.docx"]
        assert live.asked.count("step-0") == live.asked.count("step-1") == 1


@pytest.mark.asyncio
async def test_a_page_stops_its_turn_and_a_second_request_follows_it(live):
    live.hold = "step-1"
    async with live.app():
        page = live.ask()
        second = live.ask()
        await until(lambda: "step-1" in live.asked)
        await until(lambda: len(second.shown) > 1)
        assert live.asked.count("step-0") == 1
        reply = await live.post(f"/turns/{live.turn_id}/stop").reply()
        assert reply == (200, {"stopped": True})
        await asyncio.gather(page.task, second.task)
        assert "[DONE]" not in page.text + second.text
        assert live.on_disk() == [] and await live.listed() == []
        assert live.state.product_harness.admission.taken == 0
        status, body = await live.ask().reply()
        assert (status, body["detail"]["code"]) == (409, "turn_stopped")
        for path in ("stop", "received"):
            status, body = await live.post(f"/turns/{live.turn_id}/{path}").reply()
            assert (status, body["detail"]["code"]) == (404, "turn_not_found")


@pytest.mark.asyncio
async def test_another_account_in_the_same_browser_is_refused(live):
    async with live.app():
        other = str(uuid4())
        refused = [
            live.ask(account=other),
            live.post(f"/turns/{live.turn_id}/stop", account=other),
            live.post(f"/turns/{live.turn_id}/received", account=None),
            live.post("/turns/forget", {"all": True}, account=other),
            live.get(f"/turns/{live.turn_id}/stream", account=other),
        ]
        for request in refused:
            status, body = await request.reply()
            assert (status, body["detail"]["code"]) == (409, "chat_account_changed")
        status, body = await live.get("/turns/not-an-id/stream").reply()
        assert (status, body["detail"]["code"]) == (404, "turn_not_found")
        for wish in ({}, {"all": True, "conversation_ids": []}, {"all": False}):
            status, body = await live.post("/turns/forget", wish).reply()
            assert (status, body["detail"]["code"]) == (422, "turn_request_invalid")
        assert live.asked == [] and live.on_disk() == []


@pytest.mark.asyncio
async def test_without_the_header_a_closed_page_ends_its_turn_as_before(live):
    live.hold = "step-1"
    async with live.app():
        page = live.ask(account=None)
        # The model can be asked before the first line has reached the page.
        await until(lambda: "step-1" in live.asked and page.shown)
        assert page.shown[0][0] != "turn" and live.on_disk() == []
        await page.close()
        assert live.state.product_harness.admission.taken == 0
        assert await live.listed() == []


@pytest.mark.asyncio
async def test_a_refused_request_is_an_ordinary_answer_and_can_be_sent_again(live):
    async with live.app():
        empty = [{"role": "user", "content": "/xlsx"}]
        status, body = await live.ask(messages=empty).reply()
        assert status >= 400 and body["detail"]["code"] != "inference_unavailable"
        assert live.on_disk() == [] and await live.listed() == []
        page = live.ask()
        await page.task
        assert page.shown[-1] == ("message", "[DONE]")


def test_a_token_uses_none_of_the_routes_and_keeps_no_turn(product_client_live):
    client, settings = product_client_live
    headers = {**bearer(settings), "Aevra-Turn": str(settings["principals"][0])}
    for method, path in (
        ("GET", "/turns"),
        ("GET", f"/turns/{uuid4()}/stream"),
        ("POST", f"/turns/{uuid4()}/stop"),
        ("POST", "/turns/forget"),
    ):
        body = {"json": {"all": True}} if path.endswith("forget") else {}
        reply = client.request(method, PREFIX + path, headers=headers, **body)
        assert reply.status_code == 403
        assert reply.json()["detail"]["code"] == "turn_session_required"
    reply = client.post(
        PREFIX + "/chat/stream",
        headers=headers,
        json={
            "messages": [{"role": "user", "content": "Hi"}],
            "turn_id": str(uuid4()),
            "conversation_id": str(uuid4()),
        },
    )
    assert reply.status_code == 200 and "event: turn" not in reply.text


@pytest.fixture
def product_client_live(auth_settings, tmp_path, monkeypatch):
    client, inference = agent_client(tmp_path, monkeypatch, [])
    inference.transport = CoreTransport(
        inner=httpx.MockTransport(lambda request: httpx.Response(200))
    )
    with client:
        yield client, auth_settings


def test_a_connector_card_reaches_the_page_and_no_disk(
    auth_settings, tmp_path, monkeypatch
):
    client, inference, app = actions_client(
        tmp_path, monkeypatch, auth_settings, docs_google()
    )
    inference.transport = CoreTransport(
        inner=httpx.MockTransport(lambda request: httpx.Response(200))
    )
    inference.actions = [
        tool_call("google.docs.create", {"title": "MAT-1", "content": "MAT-2"})
    ]
    turn = str(uuid4())
    named = {**UI_HEADERS, "Aevra-Turn": str(auth_settings["principals"][0])}
    with client:
        pair(client, auth_settings)
        reply = client.post(
            PREFIX + "/chat/stream",
            headers=named,
            json={
                "messages": [{"role": "user", "content": "Tạo google doc báo cáo"}],
                "turn_id": turn,
                "conversation_id": str(uuid4()),
            },
        )
        assert reply.status_code == 200, reply.text
        kinds = [name for name, _ in frames(reply.text)]
        assert kinds[0] == "turn" and kinds[-1] == "error"
        assert "approval_required" in reply.text and "MAT-1" in reply.text
        folders = [path for path in tmp_path.rglob("*") if path.is_file()]
        for path in folders:
            assert b"MAT-" not in path.read_bytes(), path
        again = client.get(f"{PREFIX}/turns/{turn}/stream", headers=named)
        assert "MAT-1" in again.text
        # Another site in the same browser cannot end it.
        foreign = {**named, "Origin": "https://else.example"}
        for headers in (foreign, {"Aevra-Turn": named["Aevra-Turn"]}):
            reply = client.post(f"{PREFIX}/turns/{turn}/stop", headers=headers)
            assert reply.status_code == 403
        reply = client.post(f"{PREFIX}/turns/{turn}/received", headers=named)
        assert reply.status_code == 200
        again = client.get(f"{PREFIX}/turns/{turn}/stream", headers=named)
        assert again.status_code == 404


# --- the account and the command line ---------------------------------------------------------


def test_an_account_is_active_while_its_token_or_one_of_its_keys_is(
    auth_settings, monkeypatch
):
    owner, guest = auth_settings["principals"][0], uuid4()
    rows = []

    def key(revoked=False, over=False):
        return SimpleNamespace(principal=guest, revoked=revoked, expired=lambda: over)

    def records():
        if rows is None:
            raise ValueError("unreadable")
        return rows

    access = SimpleNamespace(store=SimpleNamespace(records=records))
    assert browser.account_active(owner) is True
    assert browser.account_active(owner, access) is True
    assert browser.account_active(guest) is False
    for keys, active in (
        ([], False),
        ([key()], True),
        ([key(revoked=True)], False),
        ([key(over=True)], False),
        ([key(revoked=True), key()], True),
    ):
        rows = keys
        assert browser.account_active(guest, access) is active
    rows = None
    # It cannot be read: nobody may be taken for gone.
    assert browser.account_active(guest, access) is None
    auth_settings["path"].chmod(0o644)
    assert browser.account_active(owner, access) is None
    monkeypatch.delenv("ASSISTANT_AUTH_FILE")
    assert browser.account_active(owner, access) is None


def test_open_streams_do_not_hold_the_stop_of_the_app_up(monkeypatch, tmp_path):
    asked = {}
    fake = SimpleNamespace(run=lambda app, **options: asked.update(options))
    monkeypatch.setitem(sys.modules, "uvicorn", fake)
    monkeypatch.setenv("ASSISTANT_AUTH_FILE", str(tmp_path / "auth.json"))
    args = SimpleNamespace(command="serve", port=7123, state_dir=None, auth_file=None)
    assert cli.execute(args) == {"stopped": True}
    assert asked["timeout_graceful_shutdown"] == 20


def test_the_app_starts_without_a_folder_for_turns(
    auth_settings, tmp_path, monkeypatch
):
    """Somebody else's folder there costs the restart, not the app."""
    (tmp_path / "state-turns").mkdir(mode=0o755)
    client, _ = agent_client(tmp_path, monkeypatch, [])
    with TestClient(client.app, base_url=BASE, client=("127.0.0.1", 49001)) as client:
        status = client.get(PREFIX + "/status", headers=bearer(auth_settings)).json()
    assert status["durable_resume"] is False


@pytest.mark.asyncio
async def test_deleting_a_chat_on_another_device_ends_its_answer(live):
    """Only the answers of chats that are really gone: one that went on elsewhere stays."""
    live.hold = "step-1"
    account = str(live.owner)
    async with live.app():
        live.state.chat_store.reserve = 0
        assert (await live.post("/chats/list", {"start": True}).reply())[0] == 200
        page = live.ask()
        await until(lambda: "step-1" in live.asked)
        store = live.state.chat_store
        row = {"id": live.chat_id, "title": "Thép", "createdAt": 1, "updatedAt": 1}
        said = {
            "id": str(uuid4()),
            "convId": live.chat_id,
            "parent": None,
            "role": "user",
            "content": "Giá thép?",
            "createdAt": 1,
            "savedAt": 1,
        }
        await asyncio.to_thread(
            store.merge, live.owner, live.chat_id, row={**row, "savedAt": 1}, have=[]
        )
        rev = (await asyncio.to_thread(store.listing, live.owner))["chats"][0][1]
        await asyncio.to_thread(
            store.add_messages, live.owner, live.chat_id, rev, [said]
        )

        async def delete(body):
            return await live.post("/chats/delete", {"owner": account, **body}).reply()

        # The device that deletes has not seen the last message: the chat stays, with its answer.
        assert await delete({"chats": [[live.chat_id, 0]]}) == (200, {"deleted": 0})
        assert (await live.listed())[0]["state"] == "running"
        rev = (await asyncio.to_thread(store.listing, live.owner))["chats"][0][1]
        assert await delete({"chats": [[live.chat_id, rev]]}) == (200, {"deleted": 1})
        await page.task
        assert await live.listed() == [] and live.on_disk() == []


@pytest.mark.asyncio
async def test_a_chat_is_deleted_also_when_its_answer_cannot_be(live, monkeypatch):
    """The chat is gone by then, so the page is not told that it is still there."""
    async with live.app():
        live.state.chat_store.reserve = 0
        assert (await live.post("/chats/list", {"start": True}).reply())[0] == 200
        page = live.ask()
        await page.task

        def broken(*_):
            raise TurnStoreError("turn_store_unavailable")

        body = {"owner": str(live.owner), "chats": [[live.chat_id, 0]]}
        with monkeypatch.context() as patch:
            patch.setattr(live.state.turns.store, "delete", broken)
            status, answer = await live.post("/chats/delete", body).reply()
        assert status == 200 and "deleted" in answer and live.on_disk()
        (turn,) = live.state.turns.turns.values()
        turn.again_at = 1e-9
        await live.state.turns.tidy()
        assert await live.listed() == [] and live.on_disk() == []


@pytest.mark.asyncio
async def test_removing_the_store_of_chats_ends_no_answer(live):
    live.hold = "step-1"
    async with live.app():
        page = live.ask()
        await until(lambda: "step-1" in live.asked)
        body = {"owner": str(live.owner), "store": True}
        assert (await live.post("/chats/delete", body).reply())[0] == 200
        live.gate.set()
        await page.task
        assert page.shown[-1] == ("message", "[DONE]")
