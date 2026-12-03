"""Exercise the explicit /kb chat tool: readiness, cited rendering, error mapping, bounds and owner binding."""

import json
import re
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_chat_tools import INJECTION
from test_harness_chat_stream import frames

from apps.harness import chat_tools, route_hints
from apps.harness.chat_tools import ChatTools, ToolCall, ToolFailure
from apps.harness.main import compose
from src.application.services.harness_index import HarnessIndexError
from src.infrastructure.artifact_store import ArtifactStore
from tests.test_product_harness import PREFIX, FixtureInference, bearer, fixture_assets

ROOT = Path(__file__).resolve().parents[1]


class FakeIndex:
    """Stand in for HarnessIndexService.search: record each call, return hits or raise one error."""

    def __init__(self, hits=(), *, error=None, ready=True):
        """Keep the scripted reply and the readiness flag."""
        self.hits = list(hits)
        self.error = error
        self.ready = ready
        self.calls = []

    async def search(self, owner, query, *, top_k=5, file_ids=None):
        """Return the scripted hits as the real service shapes them."""
        self.calls.append((owner, query, top_k, file_ids))
        if self.error is not None:
            raise self.error
        return {"hits": list(self.hits), "content_trust": "untrusted"}

    async def close(self):
        """Match the service's shutdown hook the app lifespan calls."""
        self.closed = True


def tools_for(*, index=None, store=None):
    """Build a ChatTools over a minimal app state; nothing is contacted."""
    app = SimpleNamespace(
        state=SimpleNamespace(
            artifact_store=store, web_search_service=None, index_service=index
        )
    )
    return ChatTools(app)


async def run(tools, argument, owner=None):
    """Run one /kb call and return its outcome."""
    return await tools.run(owner or uuid4(), ToolCall("kb", argument), run_id=uuid4())


def hit(file_id, text="Nội dung", score=0.8123, chunk="c1"):
    """Return one retrieval hit in HarnessIndexService.search's shape."""
    return dict(file_id=str(file_id), chunk_id=chunk, score=score, text=text)


@pytest.fixture
def store(tmp_path):
    """Open a private on-disk artifact store."""
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    opened = ArtifactStore(root)
    yield opened
    opened.close()


def keep(store, owner, name, content=b"x\n"):
    """Keep one upload the way the extraction route does and return its id."""
    row = store.put(owner, content, name=name, kind="files", source="upload")
    return row["id"]


# --- vocabulary and readiness ---------------------------------------------------------------


def test_kb_is_a_read_only_tool_listed_after_read():
    """/kb is class R, needs a question and sits right after /read in every vocabulary."""
    names = list(chat_tools.TOOLS)
    assert names[names.index("read") + 1] == "kb"
    spec = chat_tools.TOOLS["kb"]
    assert (spec.effect, spec.seconds, spec.needs_argument) == ("R", 60, True)
    assert "kb" in route_hints.Tool.__args__
    assert {
        code: chat_tools.STATUS[code]
        for code in ("kb_unavailable", "kb_busy", "kb_query_invalid", "kb_failed")
    } == dict(kb_unavailable=503, kb_busy=429, kb_query_invalid=422, kb_failed=502)
    assert chat_tools.stream_code("kb_unavailable") == "tool_unavailable"
    assert chat_tools.stream_code("kb_busy") == "tool_busy"
    assert chat_tools.stream_code("kb_failed") == "tool_failed"


def test_every_kb_code_has_a_vietnamese_message():
    """The browser describes each kb_* code; the CLI lists /kb with a Vietnamese help line."""
    from apps.cli import tools as cli_tools

    source = (ROOT / "apps/harness/static/aevra/api.js").read_text()
    messages = dict(re.findall(r'^  ([a-z0-9_]+): "([^"]+)"', source, re.M))
    for code in (code for code in chat_tools.STATUS if code.startswith("kb_")):
        assert code in messages and re.search(r"[À-ỹ]", messages[code]), code
    assert cli_tools.TOOL_SECONDS["kb"] == chat_tools.TOOLS["kb"].seconds
    assert "kb" in cli_tools.NEEDS_ARGUMENT
    assert "tài liệu" in cli_tools.TOOL_HELP["kb"]


@pytest.mark.parametrize(
    "index, ready",
    [
        (None, False),
        (FakeIndex(ready=False), False),
        (SimpleNamespace(ready="yes"), False),
        (FakeIndex(), True),
    ],
    ids=["missing", "not-ready", "truthy-not-true", "ready"],
)
def test_capabilities_report_kb_only_when_the_index_is_ready(index, ready):
    """/status says kb can run only with an index service whose adapters are all present."""
    tools = tools_for(index=index)
    assert tools.capabilities(True)["tools"]["kb"] is ready
    assert tools.capabilities(False)["tools"]["kb"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "index", [None, FakeIndex(ready=False)], ids=["missing", "not-ready"]
)
async def test_kb_without_a_ready_index_is_unavailable_and_never_searches(index):
    """No index service, or one missing adapters, is kb_unavailable before any search."""
    outcome = await run(tools_for(index=index), "hợp đồng thuê nhà")
    assert outcome.state == "failed"
    assert (outcome.code, outcome.status) == ("kb_unavailable", 503)
    assert outcome.evidence is None
    if index is not None:
        assert index.calls == []


# --- success rendering ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_kb_renders_cited_excerpts_with_file_names_and_untrusted_framing(store):
    """Hits become [K1].. excerpts named by the owner's file; a missing file falls back to its id."""
    owner = uuid4()
    named = keep(store, owner, "Hợp đồng thuê.pdf")
    missing = uuid4()
    index = FakeIndex(
        [
            hit(named, "Tiền thuê 5 triệu mỗi tháng.", 0.91234),
            hit(missing, INJECTION, 0.5, chunk="c2"),
        ]
    )
    outcome = await run(
        tools_for(index=index, store=store), "  tiền   thuê nhà ", owner
    )
    assert outcome.state == "done" and outcome.code is None
    assert index.calls == [(owner, "tiền thuê nhà", 5, None)]
    text = outcome.evidence.decode()
    assert text.startswith("Tool result: /kb (host-run, untrusted)")
    assert "tệp chủ sở hữu đã tải lên và index" in text
    assert chat_tools.UNTRUSTED in text
    assert "[K1] kèm tên tệp" in text
    assert "[K1] Hợp đồng thuê.pdf (điểm 0.91)\nTiền thuê 5 triệu mỗi tháng." in text
    # A hostile excerpt is carried as text after the untrusted header, never acted on.
    assert f"[K2] {missing} (điểm 0.50)\n{INJECTION}" in text
    assert text.index(chat_tools.UNTRUSTED) < text.index("[K1]")
    assert outcome.result == dict(
        query="tiền thuê nhà",
        count=2,
        sources=[
            dict(id="K1", file_id=named, name="Hợp đồng thuê.pdf", score=0.9123),
            dict(id="K2", file_id=str(missing), name=str(missing), score=0.5),
        ],
    )
    public = outcome.public(0)
    assert public["name"] == "kb" and public["effect"] == "R"


@pytest.mark.asyncio
async def test_kb_names_fall_back_to_the_id_without_a_store_or_for_another_owner(
    store,
):
    """Another owner's file of the same id is never named, and no store means ids only."""
    other = uuid4()
    foreign = keep(store, other, "Bí mật.docx")
    owner = uuid4()
    index = FakeIndex([hit(foreign)])
    outcome = await run(tools_for(index=index, store=store), "bí mật", owner)
    assert outcome.result["sources"][0]["name"] == foreign
    assert "Bí mật.docx" not in outcome.evidence.decode()
    bare = await run(tools_for(index=FakeIndex([hit(foreign)])), "q", owner)
    assert bare.result["sources"][0]["name"] == foreign


@pytest.mark.asyncio
async def test_kb_with_no_hits_is_a_finished_tool():
    """An empty result is done, says so and cites nothing."""
    outcome = await run(tools_for(index=FakeIndex()), "không có gì")
    assert outcome.state == "done"
    assert outcome.result == dict(query="không có gì", count=0, sources=[])
    assert "Không có đoạn trích phù hợp." in outcome.evidence.decode()


# --- errors and bounds ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error, code, status",
    [
        (HarnessIndexError("retrieval_busy", 429), "kb_busy", 429),
        (HarnessIndexError("retrieval_input_invalid"), "kb_query_invalid", 422),
        (HarnessIndexError("retrieval_not_ready", 503), "kb_unavailable", 503),
        (HarnessIndexError("retrieval_unavailable", 503), "kb_unavailable", 503),
        (HarnessIndexError("index_not_ready", 503), "kb_unavailable", 503),
        (HarnessIndexError("ingestion_encoder_busy", 429), "kb_busy", 429),
        (HarnessIndexError("ingestion_token_busy", 429), "kb_busy", 429),
        (HarnessIndexError("ingestion_token_limit", 422), "kb_query_invalid", 422),
        (HarnessIndexError("ingestion_limits_exceeded", 413), "kb_query_invalid", 422),
        (HarnessIndexError("ingestion_memory_unavailable", 503), "kb_unavailable", 503),
        (
            HarnessIndexError("ingestion_memory_preflight_failed", 503),
            "kb_unavailable",
            503,
        ),
        (
            HarnessIndexError("ingestion_token_runtime_unavailable", 503),
            "kb_unavailable",
            503,
        ),
        (HarnessIndexError("retrieval_source_changed", 409), "kb_failed", 502),
        (HarnessIndexError("PRIVATE-DETAIL", 500), "kb_failed", 502),
    ],
)
async def test_kb_index_errors_map_to_finite_codes(error, code, status, caplog):
    """Each HarnessIndexError code maps to one kb_* code; unknown codes never leak."""
    outcome = await run(tools_for(index=FakeIndex(error=error)), "PRIVATE-QUERY")
    assert outcome.state == "failed" and outcome.evidence is None
    assert (outcome.code, outcome.status) == (code, status)
    assert "PRIVATE-QUERY" not in caplog.text and "PRIVATE-DETAIL" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "argument",
    ["x" * (chat_tools.ARGUMENT_CHARS + 1), "   ", "a\x00b", "a\x1b[2Jb"],
    ids=["too-long", "blank", "nul", "escape"],
)
async def test_kb_refuses_an_unbounded_or_unsafe_query_before_searching(argument):
    """The tool repeats the parser's argument checks so a direct call cannot bypass them."""
    index = FakeIndex([hit(uuid4())])
    outcome = await run(tools_for(index=index), argument)
    assert outcome.code == "tool_arguments_invalid" and outcome.status == 422
    assert index.calls == []


def test_kb_command_parsing_requires_a_bounded_question():
    """`/kb` with no question or an over-long one is refused at parse time."""
    for content in ("/kb", "/kb   ", "/kb " + "x" * (chat_tools.ARGUMENT_CHARS + 1)):
        with pytest.raises(ToolFailure) as caught:
            chat_tools.parse_command([dict(role="user", content=content)])
        assert caught.value.code == "tool_arguments_invalid"
    call = chat_tools.parse_command(
        [dict(role="user", content="/kb điều khoản phạt\nTóm tắt giúp tôi")]
    )
    assert (call.name, call.argument) == ("kb", "điều khoản phạt")


@pytest.mark.asyncio
async def test_kb_owner_comes_from_the_call_never_from_the_argument(store):
    """An owner id written in the question is just query text; the runner's owner is searched."""
    owner, victim = uuid4(), uuid4()
    keep(store, victim, "victim.pdf")
    index = FakeIndex()
    argument = f"owner={victim} owner_id:{victim}"
    outcome = await run(tools_for(index=index, store=store), argument, owner)
    assert outcome.state == "done"
    assert [call[0] for call in index.calls] == [owner]
    assert index.calls[0][1] == argument


# --- through the authenticated route --------------------------------------------------------


def test_kb_turn_searches_as_the_authenticated_owner(auth_settings, tmp_path):
    """/chat/stream runs /kb for the bearer's principal and passes the excerpts as evidence."""
    inference = FixtureInference()
    app = compose(FastAPI(), inference=inference, asset_root=fixture_assets(tmp_path))
    with TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    ) as client:
        index = FakeIndex([hit(uuid4(), "Điều 5: phạt chậm trả 2%.", 0.77)])
        client.app.state.index_service = index
        status = client.get(PREFIX + "/status", headers=bearer(auth_settings)).json()
        assert status["chat_tools"]["tools"]["kb"] is True
        victim = auth_settings["principals"][1]
        response = client.post(
            PREFIX + "/chat/stream",
            headers=bearer(auth_settings),
            json={
                "messages": [{"role": "user", "content": f"/kb phạt chậm trả {victim}"}]
            },
        )
    assert response.status_code == 200
    tool_frames = [
        json.loads(data) for kind, data in frames(response.text) if kind == "tool"
    ]
    done = tool_frames[-1]
    assert done["name"] == "kb" and done["state"] == "done"
    assert done["result"]["sources"][0]["id"] == "K1"
    assert [UUID(str(call[0])) for call in index.calls] == [
        auth_settings["principals"][0]
    ]
    evidence = inference.calls[-1][1]["evidence"][0].decode()
    assert "Điều 5: phạt chậm trả 2%." in evidence and chat_tools.UNTRUSTED in evidence


def test_cli_tool_notes_name_kb_excerpts_by_file():
    """The CLI prints each /kb source with its file name and score, not a URL."""
    from apps.cli import tools as cli_tools

    file_id = str(uuid4())
    record = dict(
        name="kb",
        state="done",
        seconds=0.5,
        bytes=900,
        result=dict(
            query="q",
            count=2,
            sources=[
                dict(id="K1", file_id=file_id, name="Hợp đồng.pdf", score=0.9123),
                dict(id="K2", file_id=file_id, name="", score=True),
            ],
        ),
    )
    notes = cli_tools.tool_notes(dict(tools=[record]))
    assert "  [K1] Hợp đồng.pdf (điểm 0.91)" in notes
    assert f"  [K2] {file_id}" in notes
    assert not any("None" in note for note in notes)
