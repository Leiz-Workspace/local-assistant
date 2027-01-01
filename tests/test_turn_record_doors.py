"""Every tool of a turn that runs again gives what it gave, without running (ADR-259)."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from apps.harness import code_tool, edit_plan_tool, recall
from apps.harness.chat_tools import TOOLS, ChatTools, ToolCall, ToolFailure
from src.application.services.code_intent import CodeInput
from src.application.services.connectors import ConnectorError
from src.application.services.harness_memory import HarnessMemoryStore
from src.application.services.tool_registry import (
    MEMORY_PROPOSED_TEXT,
    ToolRegistry,
    ToolResult,
)
from src.application.services.turn_record import RecordedFailure
from src.application.services.workspace_policy import WorkspaceAccessError
from src.infrastructure.chat_store import FoundChat
from tests import test_agent_memory_auto as memory_tests
from tests.test_agent_create_tools import ReadyTools, answer, call
from tests.test_connector_registry import FakeTurn, manifest
from tests.test_turn_record import OWNER, attempt, files, kept, stored  # noqa: F401


def tools_over(kept, **state):  # noqa: F811
    """The chat tools over a small app."""
    state = (
        dict(artifact_store=kept.artifacts, web_search_service=None, index_service=None)
        | state
    )
    return ChatTools(SimpleNamespace(state=SimpleNamespace(**state)))


def upload(kept, text="Giá thuê là 5 triệu.\nĐặt cọc 2 tháng.\n"):  # noqa: F811
    return kept.artifacts.put(
        OWNER, text.encode(), name="hop-dong.txt", kind="files", source="upload"
    )


# --- the chat tools --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(TOOLS))
async def test_every_chat_tool_runs_once_and_gives_the_same(kept, name):  # noqa: F811
    ran, shown = [], []
    tools = tools_over(kept)

    async def handler(owner, call, run_id):
        ran.append(run_id)
        row = []
        if TOOLS[name].effect != "R":
            row = [stored(kept, run_id)]
        return "Kết quả ế", {"n": (1, 2), "sources": [{"id": "S1"}]}, row, True

    setattr(tools, "tool_" + name.replace("-", "_"), handler)
    for _ in range(2):
        async with attempt(kept) as record:
            asked = ToolCall(name, "câu hỏi")
            outcome = await tools.run(OWNER, asked, run_id=record.run_id)
            assert outcome.call is asked and type(outcome.evidence) is bytes
            shown.append({**outcome.public(), "id": None})
            shown[-1]["evidence"] = outcome.evidence
    assert len(ran) == 1
    first, again = (json.dumps(item, default=repr) for item in shown)
    assert first == again
    assert shown[1]["truncated"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["search", "docx"])
async def test_a_failed_chat_tool_fails_the_same_way(kept, name):  # noqa: F811
    ran, tools = [], tools_over(kept)

    async def handler(owner, call, run_id):
        ran.append(1)
        raise ToolFailure("search_unavailable")

    setattr(tools, "tool_" + name, handler)
    for _ in range(2):
        async with attempt(kept) as record:
            outcome = await tools.run(OWNER, ToolCall(name, "x"), run_id=record.run_id)
            assert (outcome.code, outcome.status) == ("search_unavailable", 503)
            assert outcome.failed and outcome.evidence is None
    assert ran == [1]


@pytest.mark.asyncio
async def test_a_deleted_file_is_not_read_from_the_record(kept, monkeypatch):  # noqa: F811
    ran, tools = [], tools_over(kept)
    row = upload(kept)

    async def handler(owner, call, run_id):
        ran.append(1)
        return "Giá thuê là 5 triệu.", {"file_id": row["id"]}, []

    monkeypatch.setattr(tools, "tool_read", handler)
    for _ in range(2):
        async with attempt(kept) as record:
            await tools.run(OWNER, ToolCall("read", "x"), run_id=record.run_id)
    assert ran == [1]
    kept.artifacts.remove(OWNER, UUID(row["id"]), "files")
    async with attempt(kept) as record:
        await tools.run(OWNER, ToolCall("read", "x"), run_id=record.run_id)
    assert ran == [1, 1]


@pytest.mark.asyncio
async def test_the_files_and_the_chat_go_by_one_time(kept):  # noqa: F811
    times = iter([datetime(2026, 12, 31, 16, 59, 59, tzinfo=timezone.utc)])
    app = SimpleNamespace(state=SimpleNamespace())
    tools = ChatTools(app, clock=lambda: next(times))
    seen = []
    for _ in range(2):
        async with attempt(kept):
            seen += [tools.clock(), tools.clock()]
    assert len(set(seen)) == 1 and seen[0].year == 2026


# --- the tools of the loop -------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["code.run", "code.run-files", "file.edit_plan"])
async def test_a_program_or_an_edit_runs_once_and_its_file_goes_on_in_the_turn(
    kept,  # noqa: F811
    monkeypatch,
    way,
):
    ran, row = [], upload(kept)

    async def run(*arguments, **options):
        ran.append(way)
        made = stored(kept, turn_run(arguments), "bang.xlsx")
        return ToolResult(
            "Đã chạy",
            (made,),
            display={"status": "completed", "exit_code": 0, "rows": [[1, "ế"]]},
            opened=("bang.xlsx",),
        )

    def turn_run(arguments):
        return next(item for item in arguments[3:] if type(item) is UUID)

    monkeypatch.setattr(code_tool, "run_code_tool", run)
    monkeypatch.setattr(edit_plan_tool, "run_edit_plan", run)
    results, held = [], []
    for _ in range(2):
        async with attempt(kept) as record:
            registry = ToolRegistry(
                ReadyTools(),
                OWNER,
                store=kept.artifacts,
                code_runner=SimpleNamespace(ready=True),
                code_requested=True,
                code_inputs=(
                    CodeInput(str(row["id"]), "bang.csv", 3, UUID(row["id"])),
                ),
                file_edit=way == "file.edit_plan",
                file_code=way != "code.run",
                file_latest="Sửa bảng",
            )
            spec = registry._code_spec()
            assert spec.name == way.removesuffix("-files")
            results.append(await spec.handler({"source": "bang.xlsx"}))
            held.append([item.name for item in registry.file_outputs])
            assert registry.run_id == record.run_id
    assert ran == [way]
    assert results[0] == results[1] and results[0].display == results[1].display
    assert results[1].opened == ("bang.xlsx",)
    assert held[0] == held[1]
    assert files(kept) == ["bang.xlsx"]


@pytest.mark.asyncio
async def test_the_files_of_the_user_are_read_once(kept, monkeypatch):  # noqa: F811
    monkeypatch.setattr(
        "src.infrastructure.file_verifier.verify_file", lambda *args, **kwargs: None
    )
    row = upload(kept)
    calls = [
        ("file.outline", {"file_id": row["id"]}),
        (
            "file.read_range",
            {"file_id": row["id"], "unit": "line", "start": 1, "end": 1},
        ),
        ("file.grep", {"file_id": row["id"], "pattern": "cọc"}),
    ]
    opened, counts, real = [], [], kept.artifacts.open

    def watched(*arguments, **options):
        opened.append(arguments)
        return real(*arguments, **options)

    monkeypatch.setattr(kept.artifacts, "open", watched)
    seen = []
    for _ in range(2):
        async with attempt(kept):
            registry = ToolRegistry(tools_over(kept), OWNER, store=kept.artifacts)
            results = [await registry.execute(name, args) for name, args in calls]
            seen.append((results, registry.opened_files, registry.unread))
            counts.append(len(opened))
    assert counts[0] > 0 and counts[1] == counts[0]
    assert seen[0] == seen[1]
    assert "Đặt cọc" in seen[1][0][2].text
    kept.artifacts.remove(OWNER, UUID(row["id"]), "files")
    async with attempt(kept):
        registry = ToolRegistry(tools_over(kept), OWNER, store=kept.artifacts)
        with pytest.raises(Exception) as caught:
            await registry.execute(*calls[2])
        assert "Đặt cọc" not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["file.search", "knowledge.search"])
async def test_a_search_in_the_files_is_done_once(kept, name):  # noqa: F811
    ran, row = [], upload(kept)
    hit = {"file_id": row["id"], "chunk_id": "c", "score": 0.5, "text": "Đặt cọc"}

    class Retrieval:
        def operation(self, owner, query, **options):
            return self

        async def __aenter__(self):
            ran.append(1)
            return {"hits": [hit]}, None

        async def __aexit__(self, *error):
            return None

    seen = []

    async def search():
        registry = ToolRegistry(
            tools_over(kept),
            OWNER,
            store=kept.artifacts,
            retrieval=Retrieval(),
            max_items=20,
        )
        result = await registry.execute(name, {"query": "đặt cọc", "top_k": 3})
        seen.append((result.text, registry.opened_files))

    for _ in range(2):
        async with attempt(kept):
            await search()
    assert ran == [1] and seen[0] == seen[1] and "Đặt cọc" in seen[1][0]
    # The text of a deleted file does not live on in the record.
    kept.artifacts.remove(OWNER, UUID(row["id"]), "files")
    async with attempt(kept):
        await search()
    assert ran == [1, 1]


@pytest.mark.asyncio
async def test_a_connector_read_is_done_once(kept):  # noqa: F811
    turns = [FakeTurn(manifest(OWNER)) for _ in range(2)]
    for turn in turns:
        async with attempt(kept):
            registry = ToolRegistry(
                ReadyTools(),
                OWNER,
                connectors=turn,
                connector_names=("google.gmail.search",),
            )
            result = await registry.execute("google.gmail.search", {"query": "hẹn"})
            assert result.text.endswith("fake result of google.gmail.search")
    assert [len(turn.calls) for turn in turns] == [1, 0]


@pytest.mark.asyncio
async def test_a_failed_connector_read_keeps_its_code(kept):  # noqa: F811
    turn = FakeTurn(manifest(OWNER), fail="connector_unavailable")
    for _ in range(2):
        async with attempt(kept):
            registry = ToolRegistry(
                ReadyTools(),
                OWNER,
                connectors=turn,
                connector_names=("google.gmail.search",),
            )
            with pytest.raises(ConnectorError) as caught:
                await registry.execute("google.gmail.search", {"query": "hẹn"})
            assert caught.value.code == "connector_unavailable"
    assert len(turn.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("effect", "times"), [("R", 1), ("W", 2)])
async def test_an_mcp_read_is_done_once_and_any_other_goes_by_its_approval(
    kept,  # noqa: F811
    effect,
    times,
):
    from src.application.services.tool_registry import _mcp_executor

    ran = []

    async def execute(owner, name, args):
        ran.append(args)
        return SimpleNamespace(text="MCP evidence (untrusted):\nx")

    registry = SimpleNamespace(
        bindings={"mcp.git.log": SimpleNamespace(effect=effect)}, execute=execute
    )
    for _ in range(2):
        async with attempt(kept):
            result = await _mcp_executor(registry, OWNER, "mcp.git.log")({"n": 1})
            assert result.text == "MCP evidence (untrusted):\nx"
    assert len(ran) == times


@pytest.mark.asyncio
async def test_a_workspace_read_is_done_once(kept):  # noqa: F811
    ran = []

    class Run:
        async def execute(self, raw):
            ran.append(json.loads(raw)["name"])
            if ran[-1] == "workspace.read":
                raise WorkspaceAccessError("workspace_path_invalid", 422)
            return b'{"found":"\xe1\xba\xbf"}'

    for _ in range(2):
        async with attempt(kept):
            registry = ToolRegistry(ReadyTools(), OWNER, workspace_tools=Run())
            result = await registry.execute("workspace.search", {"query": "x"})
            assert result.text == '{"found":"ế"}'
            with pytest.raises((RuntimeError, RecordedFailure)) as caught:
                await registry.execute("workspace.read", {"path": "../x"})
            assert caught.value.code == "workspace_path_invalid"
    assert ran == ["workspace.search", "workspace.read"]


@pytest.mark.asyncio
async def test_a_memory_is_saved_once(kept, tmp_path, monkeypatch):  # noqa: F811
    root = tmp_path / "memory"
    root.mkdir(mode=0o700)
    store = HarnessMemoryStore(root)
    monkeypatch.setattr(memory_tests, "uuid4", lambda: OWNER)
    seen = []
    for _ in range(2):
        async with attempt(kept):
            registry, _ = memory_tests.registry_for(store)
            result, events = await memory_tests.run(
                registry, [memory_tests.remember(), answer("Đã nhớ.")]
            )
            seen.append((result.observations[0].text, result.observations[0].state))
            assert len(store.view(OWNER).entries) == 1
    assert seen[0] == seen[1]


@pytest.mark.asyncio
async def test_after_a_recorded_mail_was_read_a_memory_is_still_only_proposed(
    kept,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """What makes a turn careful comes back with the reading, not from a saved mark."""
    root = tmp_path / "memory"
    root.mkdir(mode=0o700)
    store = HarnessMemoryStore(root)
    monkeypatch.setattr(memory_tests, "uuid4", lambda: OWNER)
    mail = FakeTurn(manifest(OWNER))
    spec = ToolRegistry(
        ReadyTools(),
        OWNER,
        connectors=mail,
        connector_names=("google.gmail.search",),
    ).get("google.gmail.search")
    for number in range(2):
        async with attempt(kept):
            registry, _ = memory_tests.registry_for(store)
            registry._specs[spec.name] = spec
            actions = [call(spec.name, {"query": "hẹn"})]
            if number:
                # Only the second attempt comes so far.
                actions += [memory_tests.remember()]
            result, _ = await memory_tests.run(registry, [*actions, answer("Xong.")])
    assert len(mail.calls) == 1
    assert store.view(OWNER).entries == ()
    assert MEMORY_PROPOSED_TEXT in result.observations[-1].text


# --- around the loop -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_outline_of_the_files_is_made_once_also_when_there_is_none(
    kept,  # noqa: F811
    monkeypatch,
):
    ran, row = [], upload(kept)
    item = SimpleNamespace(name="a.docx", file_id=row["id"])
    for made in ({"text": "ế", "earlier": False}, None):

        async def outline(*arguments):
            ran.append(1)
            return made

        monkeypatch.setattr(code_tool, "outline_now", outline)
        kept.turn = str(uuid4())
        for _ in range(2):
            async with attempt(kept):
                found = await code_tool.host_outline(
                    None, kept.artifacts, OWNER, [item], "tóm tắt"
                )
                assert found == made
    assert ran == [1, 1]


@pytest.mark.asyncio
async def test_earlier_conversations_are_looked_for_once(kept, monkeypatch):  # noqa: F811
    ran, there = [], {"id": [3, False]}
    chat = FoundChat("id", "Kho", 5, {"topic": "kho"}, [{"at": 1, "user": "ế"}])

    async def search(*arguments):
        ran.append(1)
        return [chat]

    async def wanted(*arguments):
        return SimpleNamespace(about="kho", days_back=None)

    monkeypatch.setattr(recall, "search", search)
    monkeypatch.setattr(recall.request_intent, "earlier_chat", wanted)
    store = SimpleNamespace(
        latest=lambda *_, **__: ["another"],
        standing=lambda owner, ids: {i: there[i] for i in ids if i in there},
    )

    async def look():
        async with attempt(kept):
            return await recall.old_chats(None, store, OWNER, "Kho thuê bao nhiêu?")

    assert [await look(), await look()] == [[chat], [chat]]
    # Its record was written in the meantime: nothing that was read is wrong now.
    there["id"] = [3, True]
    assert await look() == [chat] and ran == [1]
    # A conversation that was deleted meanwhile does not live on in the record.
    there.clear()
    await look()
    assert ran == [1, 1]


@pytest.mark.asyncio
async def test_a_text_file_of_the_answer_is_made_once(kept, monkeypatch):  # noqa: F811
    from apps.harness import chat_text_file, document_tools

    ran = []

    class Office:
        async def create(self, kind, spec, images):
            ran.append("create")
            return b"PK", None

    async def finish(tools, owner, call, run_id, content, name, kind):
        return stored(kept, run_id, name)

    monkeypatch.setattr(document_tools, "finish_output", finish)
    tools = SimpleNamespace(office=Office())

    async def wanted(*arguments):
        return "Thư mời họp", ["Kính gửi anh An,", "Mời anh họp."]

    monkeypatch.setattr(chat_text_file, "wanted", wanted)
    results = []
    for _ in range(2):
        async with attempt(kept):
            results.append(
                await chat_text_file.made(tools, OWNER, None, "đưa vào Word", "")
            )
    assert ran == ["create"] and results[0] == results[1]
    assert results[0].artifacts[0]["run_id"]
    assert len(files(kept)) == 1
