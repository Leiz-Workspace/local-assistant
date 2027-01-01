"""A whole turn over the real route: broken off anywhere, it comes to the same end (ADR-259)."""

import asyncio
import json
import re
import shutil
import sys
import threading
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from apps.harness import chat_tools, document_tools
from apps.harness.core_pool import CHAT, CoreTransport
from apps.harness.inference import ProductInference
from src.application.ports.search import SearchHit
from src.application.services.turn_record import RECORD, TurnRecord, clean_at_start
from src.infrastructure import office_create
from src.infrastructure.turn_store import TurnStore
from tests import test_agent_create_tools as agent_tools
from tests.test_agent_create_tools import agent_client
from tests.test_answers_with_files import filled
from tests.test_harness_chat_stream import frames
from tests.test_o3_cut_steps import call, step
from tests.test_o3_loop import core  # noqa: F401
from tests.test_product_harness import PREFIX, bearer, fixture_assets

TEXT = (
    "Tìm trên web giá thép hôm nay, tính 12*7 rồi tạo tệp Word báo cáo tuần giúp mình"
)
ANSWER = "Giá thép là 15.200 đồng [S1], 12*7 = 84. Tệp báo cáo ở ngay bên dưới."
STEPS = [
    step(call("web.search", json.dumps({"query": "giá thép hôm nay"}))),
    step(call("calc", json.dumps({"expression": "12*7"}))),
    step(
        call("doc.create_docx", json.dumps({"request": "Báo cáo tuần: giá thép, 84"}))
    ),
    {"finish_reason": "stop", "message": {"content": ANSWER}},
]
OWN_QUESTION = {
    "type": "object",
    "properties": {"own": {"type": "string"}},
    "required": ["own"],
    "additionalProperties": False,
}


class NoNetwork:
    """Opens no page, so that no test looks up an address."""

    def __init__(self, **options):
        pass

    async def fetch(self, url, **options):
        raise RuntimeError("no_network")

    async def shutdown(self):
        pass


class Recorded:
    """The app with the record of one turn around its stream, as ``Turns`` holds it."""

    def __init__(self, app, store, owner, turn):
        self.app, self.store, self.owner, self.turn = app, store, owner, turn
        self.record = None

    async def __call__(self, scope, receive, send):
        if not scope.get("path", "").endswith("/chat/stream"):
            return await self.app(scope, receive, send)
        artifacts = self.app.state.artifact_store
        if self.store.turns():
            self.record = await TurnRecord.load(
                self.store, self.owner, self.turn, artifacts=artifacts
            )
        else:
            self.record = await TurnRecord.create(
                self.store, self.owner, self.turn, artifacts=artifacts
            )
        await self.record.start()
        token = RECORD.set(self.record)
        try:
            await self.app(scope, receive, send)
        finally:
            RECORD.reset(token)
            await self.record.close()


@pytest.fixture
def turn(core, auth_settings, tmp_path, monkeypatch):  # noqa: F811
    """Run one attempt of the scripted turn; what it asked for and showed."""
    store = TurnStore(tmp_path / "state-turns", reserve_bytes=0)
    owner, identifier = auth_settings["principals"][0], str(uuid4())
    ran, asked, prompts = [], [], []

    async def handler(request):
        if request.url.path != CHAT:
            return httpx.Response(404)
        sent = json.loads(request.content)
        prompts.append(json.dumps(sent["messages"], ensure_ascii=False))
        assert not sent.get("stream"), "the loop's own answer is the last one"
        if form := sent.get("response_format"):
            schema = form.get("schema") or form["json_schema"]["schema"]
            asked.append("question")
            text = json.dumps(filled(schema, {"own": "thép"}))
            item = {"finish_reason": "stop", "message": {"content": text}}
            return httpx.Response(200, json={"choices": [item]})
        # The step by what the turn has so far, as a model would choose it.
        done = sum(message["role"] == "tool" for message in sent["messages"])
        asked.append(f"step-{done}")
        return httpx.Response(200, json={"choices": [STEPS[done]]})

    async def snippets(owner, query, *, wait):
        ran.append("search")
        hit = SearchHit("Giá thép", "https://thep.example/gia", "15.200 đồng")
        return {"query": query, "hits": [hit]}

    async def create_document(tools, owner, call, run_id):
        ran.append("docx")
        await tools.inference.plan(
            [{"role": "user", "content": f"Viết {call.argument}"}], schema=OWN_QUESTION
        )
        row = tools.app.state.artifact_store.put(
            owner,
            b"PK docx",
            name="bao-cao-tuan.docx",
            kind="artifacts",
            source="tool",
            tool="doc.create_docx",
            run_id=run_id,
        )
        text = f'Host đã tạo tệp "{row["name"]}" lúc {tools.clock():%H:%M:%S.%f}.'
        return text, dict(artifact_id=row["id"], name=row["name"]), [row]

    monkeypatch.setattr(chat_tools, "BoundedWebFetcher", NoNetwork)
    monkeypatch.setattr(office_create, "ready", lambda kind: True)
    monkeypatch.setattr(document_tools, "create_document", create_document)

    # Each attempt is another start of the app over the same folders.
    assets = fixture_assets(tmp_path)
    monkeypatch.setattr(agent_tools, "fixture_assets", lambda folder: assets)

    def run(**more):
        ran.clear()
        asked.clear()
        prompts.clear()
        client, _ = agent_client(tmp_path, monkeypatch, [])
        app = client.app
        run.recorded = Recorded(app, store, owner, identifier)
        with TestClient(
            run.recorded,
            base_url="http://127.0.0.1:7090",
            client=("127.0.0.1", 49001),
        ) as client:
            pool = CoreTransport(inner=httpx.MockTransport(handler))
            harness = app.state.product_harness
            harness.inference = ProductInference(transport=pool)
            harness.chat_tools.inference = harness.inference
            app.state.web_search_service = SimpleNamespace(snippets=snippets)
            clean_at_start(store, app.state.artifact_store)
            reply = client.post(
                PREFIX + "/chat/stream",
                headers=bearer(auth_settings),
                json={
                    "preset": "fast",
                    "stream": True,
                    "messages": [{"role": "user", "content": TEXT}],
                    **more,
                },
            )
            run.memory = app.state.memory_store
            kept = app.state.artifact_store.list(owner, "artifacts")
        assert reply.status_code == 200, reply.text
        return SimpleNamespace(
            shown=shown(reply.text),
            asked=list(asked),
            ran=list(ran),
            prompts=list(prompts),
            files=[(row["name"], row["run_id"]) for row in kept],
            text=reply.text,
            record=run.recorded.record,
        )

    run.owner, run.recorded_turn = owner, identifier
    run.state = tmp_path / "state"
    run.state.mkdir(mode=0o700, exist_ok=True)
    run.log = tmp_path / "state-turns" / str(owner) / (identifier + ".jsonl")
    yield run
    store.close()


def shown(text):
    """What the page is shown, without the ids and measured times of one attempt."""
    rows = []
    for kind, data in frames(text):
        data = re.sub(
            r'"(id|artifact_id|run_id|created_at|last_used_at)": ?"[^"]*"',
            '"id":0',
            data,
        )
        data = re.sub(r'"(ms|seconds|created)": ?[0-9.]+', '"ms":0', data)
        rows.append((kind, data))
    return rows


def test_a_turn_that_runs_again_asks_core_nothing_and_runs_no_tool(turn):
    first = turn()
    assert first.ran == ["search", "docx"]
    assert [item for item in first.asked if item != "question"] == [
        "step-0",
        "step-1",
        "step-2",
        "step-3",
    ]
    assert "84" in first.text and "bao-cao-tuan.docx" in first.text
    again = turn()
    assert (again.asked, again.ran) == ([], [])
    # The question inside the tool is not even looked up: the whole tool is replayed.
    assert again.record.made == {}
    assert again.record.replayed["model"] == len(first.asked) - 1
    assert again.shown == first.shown
    assert (
        again.files == first.files == [("bao-cao-tuan.docx", str(again.record.run_id))]
    )


NOTES = [
    {"name": f"ghi-chu-{n}.txt", "content": f"Kho {n} giá {n} triệu.\nCọc {n} tháng."}
    for n in (1, 2, 3)
]


def test_a_memory_saved_meanwhile_and_notes_change_nothing(turn):
    """The memory block is that of the first attempt, whatever was saved since."""
    first = turn(attachments=NOTES)
    turn.memory.add(
        turn.owner, "Người dùng thích giá theo tấn.", "fact", origin="explicit"
    )
    again = turn(attachments=NOTES)
    assert (again.asked, again.ran) == ([], [])
    assert again.shown == first.shown
    # Another turn does read it, and so asks something else.
    turn.recorded.store.delete(turn.owner, turn.recorded.turn)
    assert "giá theo tấn" in "".join(turn(attachments=NOTES).prompts)


LIKES = "Người dùng thích giá theo tấn."


def resumed_after(turn, kind, **more):
    """Cut the record behind its first line of this kind, as a killed app leaves it."""
    lines = turn.log.read_bytes().splitlines(keepends=True)
    last = next(n for n, line in enumerate(lines) if json.loads(line).get("k") == kind)
    turn.log.write_bytes(b"".join(lines[: last + 1]))
    return turn(**more)


@pytest.mark.parametrize("way", ["delete", "reset", "off", "update", "keep"])
def test_a_memory_that_is_gone_or_changed_does_not_come_back(turn, way):
    turn()
    entry, _ = turn.memory.add(turn.owner, LIKES, "fact", origin="explicit")
    turn.recorded.store.delete(turn.owner, turn.recorded.turn)
    first = turn()
    assert "giá theo tấn" in "".join(first.prompts)
    if way == "delete":
        turn.memory.delete(turn.owner, entry["id"])
    elif way == "reset":
        turn.memory.reset(turn.owner)
    elif way == "off":
        turn.memory.set_settings(turn.owner, use_memory=False)
    elif way == "update":
        turn.memory.update(
            turn.owner, entry["id"], text="Người dùng thích giá theo cây.", rev=1
        )
    again = resumed_after(turn, "memory")
    said = "".join(again.prompts)
    assert said and ("giá theo tấn" in said) == (way == "keep")
    assert ("giá theo cây" in said) == (way == "update")
    # The one worked out again is the one of every later attempt.
    last = turn()
    assert last.asked == [] and last.shown == again.shown


def test_what_the_turn_itself_changed_in_memory_changes_no_prompt(turn):
    """It saved one entry and put another right before it broke off."""
    mine = {"turn_id": turn.recorded_turn}
    turn(**mine)
    store = turn.memory
    entry, _ = store.add(turn.owner, LIKES, "fact", origin="explicit")
    other, _ = store.add(turn.owner, "Người dùng ở Huế.", "fact", origin="explicit")
    turn.recorded.store.delete(turn.owner, turn.recorded.turn)
    first = turn(**mine)
    better = "Người dùng thích giá theo cây."
    change = {"op": "update", "entry_id": entry["id"], "text": better, "kind": "fact"}
    store.apply(turn.owner, [change], origin="explicit", source=mine)
    store.add(
        turn.owner, "Người dùng có hai kho.", "fact", origin="explicit", source=mine
    )
    again = turn(**mine)
    assert again.asked == [] and again.shown == first.shown
    # Made anew for another reason, the block still leaves out what this turn added.
    store.delete(turn.owner, other["id"])
    said = "".join(resumed_after(turn, "memory", **mine).prompts)
    assert better in said and "hai kho" not in said and "Huế" not in said


def test_reads_that_end_in_another_order_are_found_again(turn, monkeypatch):
    """The slow one is named first; from the record both are there at once."""
    both = step(
        call("web.search", json.dumps({"query": "giá thép hôm nay"})),
        call("calc", json.dumps({"expression": "12*7"})),
    )
    monkeypatch.setattr(sys.modules[__name__], "STEPS", [both, None, *STEPS[2:]])
    ended, search, calc = (
        threading.Event(),
        chat_tools.ChatTools.tool_search,
        chat_tools.ChatTools.tool_calc,
    )

    async def slow(self, *arguments):
        await asyncio.to_thread(ended.wait, 10)
        # The result of the other one is told by then.
        await asyncio.sleep(0.05)
        return await search(self, *arguments)

    async def fast(self, *arguments):
        try:
            return await calc(self, *arguments)
        finally:
            ended.set()

    monkeypatch.setattr(chat_tools.ChatTools, "tool_search", slow)
    monkeypatch.setattr(chat_tools.ChatTools, "tool_calc", fast)
    first = turn()
    assert first.ran == ["search", "docx"]
    shown_first = [
        json.loads(data)["call_id"]
        for kind, data in first.shown
        if kind == "tool_result"
    ]
    assert shown_first[:2] == ["0.1", "0.0"]
    again = turn()
    assert (again.asked, again.ran, again.record.interrupted) == ([], [], None)


def test_broken_off_after_any_line_it_ends_the_same_with_one_file(turn):
    nothing = shutil.copytree(turn.state, turn.state.with_name("nothing-made"))
    first = turn()
    made = shutil.copytree(turn.state, turn.state.with_name("made"))
    lines = turn.log.read_bytes().splitlines(keepends=True)
    assert len(lines) > 8
    ran = []
    for count in range(1, len(lines)):
        # The app was killed while it wrote the next line.
        turn.log.write_bytes(b"".join(lines[:count]) + lines[count][:9])
        kinds = [json.loads(line)["r"] for line in lines[:count]]
        # The file may be there as soon as its step began.
        shutil.rmtree(turn.state)
        shutil.copytree(made if "begin" in kinds else nothing, turn.state)
        # ``sizes`` is measured at the start of the app.
        turn.recorded.store.sizes.clear()
        turn.recorded.store._scan()
        again = turn()
        ran.append(again.ran)
        assert again.shown == first.shown, count
        assert [name for name, _ in again.files] == ["bao-cao-tuan.docx"], count
        assert ("docx" in again.ran) == ("done" not in kinds), count
        assert len(again.asked) == len(first.asked) - kinds.count("model"), count
    assert ran[0] == ["search", "docx"] and ran[-1] == []


def test_the_record_holds_no_second_copy_of_the_prompt(turn):
    turn()
    rows = [json.loads(line) for line in turn.log.read_text().splitlines()]
    assert UUID(rows[0]["run_id"])
    for row in rows[1:]:
        if row["r"] != "once":
            assert TEXT not in json.dumps(row, ensure_ascii=False)
