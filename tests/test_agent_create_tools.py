"""Exercise the O2 creation tools: catalog readiness, schemas, follow-ups, artifacts and admission."""

import asyncio
import json
import os
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_harness_chat_stream import frames
from test_o2_action_grammar import conforms

from apps.harness import chat_tools, document_tools
from apps.harness.chat_tools import ChatTools
from apps.harness.generation import GenerationJobs
from apps.harness.inference import (
    CREATE_ACTION_POLICY as ACTION_POLICY,
    ProductInference,
)
from apps.harness.main import compose
from src.application.ports.media_generation import GenerationError
from apps.harness import routes as harness_routes
from src.application.services.agent_loop import (
    CREATE_AFTER,
    FAILED_CREATION,
    FOLLOW_UPS,
    AgentError,
    AgentLoop,
    build_action_schema,
    next_catalog,
)
from src.application.services.mcp_adapter import McpAdapter, McpServer, McpTool
from src.application.services.mcp_registry import McpBinding, McpRegistry
from src.application.services.tool_registry import (
    ARGS_SCHEMAS,
    CREATE_DESCRIPTIONS,
    CREATE_TOOLS,
    CREATE_TOOLS_ENV,
    IMAGE_TOOL_ENV,
    MAX_CREATE_ITEMS,
    MAX_ITEMS,
    MUSIC_TOOL_ENV,
    PROMPT_CHARS,
    PROMPT_TOOLS,
    REQUEST_CHARS,
    CreationFlags,
    ToolRegistry,
    creation_seconds,
)
from src.infrastructure import image_generation, office_create
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.music_generation import MUSIC_FLAG
from tests.test_chat_tool_image import FakeBackend
from tests.test_product_harness import PREFIX, FixtureInference, bearer, fixture_assets

# The measured production read catalog (ADR-203 §12): the historical first eight tools,
# with time.now listed after the other reads (ADR-206).
READ_TOOLS = [
    "calc",
    "web.search",
    "web.fetch",
    "knowledge.search",
    "file.outline",
    "file.read_range",
    "file.grep",
    "time.now",
]
ALL_ON = CreationFlags(documents=True, image=True, music=True)
# The five creation tools measured before ADR-209. A catalog not narrowed by request offers
# at most MAX_CREATE_ITEMS of them in order, so doc.create_pdf and deck.create_pptx (appended
# after image.generate) are offered only when a message asks for them.
MEASURED_CREATE = list(CREATE_TOOLS)[:5]
needs_sandbox = pytest.mark.skipif(
    not os.path.exists("/usr/bin/bwrap"), reason="needs /usr/bin/bwrap"
)


def call(tool, args):
    return {"action": {"call": {"tool": tool, "args": args}}}


def answer(text):
    return {"action": {"answer": {"text": text}}}


class ReadyTools:
    """Chat tools stub: per-tool readiness and a recorded run that stores nothing."""

    def __init__(self, ready=(), *, failed=None):
        self.ready, self.failed, self.calls = set(ready), failed, []

    def creation_ready(self, name):
        return name in self.ready

    async def run(self, owner, call, run_id):
        self.calls.append((owner, call, run_id))
        if self.failed:
            return SimpleNamespace(failed=True, code=self.failed, evidence=None)
        row = dict(id=str(uuid4()), name=f"{call.name}.out", size=3)
        return SimpleNamespace(
            failed=False,
            code=None,
            result=None,
            evidence=f"created {call.name}".encode(),
            artifacts=[row],
        )


class Retrieval:
    def operation(self, *args, **kwargs):
        raise AssertionError("not called")


def full_registry(tools, **kwargs):
    """A registry with every read tool dependency present and, unless given, both flags on."""
    kwargs.setdefault("creation", ALL_ON)
    return ToolRegistry(
        tools,
        uuid4(),
        retrieval=Retrieval(),
        store=SimpleNamespace(),
        memory=SimpleNamespace(),
        **kwargs,
    )


class Scripted:
    """Return scripted O2 actions and record each step's offered catalog."""

    def __init__(self, actions):
        self.actions, self.catalogs = list(actions), []

    async def action(self, messages, *, catalog=(), **options):
        self.catalogs.append([item["name"] for item in catalog])
        return json.dumps(self.actions.pop(0), ensure_ascii=False)


# --- catalog and schemas ---------------------------------------------------------------------


def test_creation_tools_follow_readiness_one_by_one():
    """Each creation tool is offered only while its explicit chat tool reports ready."""
    assert [item["name"] for item in full_registry(ReadyTools()).catalog()] == (
        READ_TOOLS
    )
    for name, explicit in CREATE_TOOLS.items():
        names = [
            item["name"] for item in full_registry(ReadyTools({explicit})).catalog()
        ]
        assert names == READ_TOOLS + [name]
    every = full_registry(ReadyTools(CREATE_TOOLS.values())).catalog()
    assert [item["name"] for item in every] == READ_TOOLS + MEASURED_CREATE
    assert {item["effect"] for item in every if item["name"] in CREATE_TOOLS} == {"A"}


def test_creation_tools_come_from_the_capability_registry():
    """CREATE_TOOLS and the catalog descriptions are the registry's create rows (ADR-210)."""
    from src.application.services import capabilities

    assert CREATE_TOOLS == capabilities.create_tools()
    every = full_registry(ReadyTools(CREATE_TOOLS.values())).catalog()
    for item in every:
        assert item["description"] == capabilities.BY_ID[item["name"]].description
        assert item["effect"] == capabilities.BY_ID[item["name"]].effect


def test_tools_without_readiness_or_raising_fail_closed():
    """A tools object without creation_ready, or one that raises, offers no creation tool."""

    class Raising(ReadyTools):
        def creation_ready(self, name):
            raise RuntimeError("probe")

    for tools in (SimpleNamespace(run=None), Raising()):
        names = [item["name"] for item in full_registry(tools).catalog()]
        assert not set(names) & set(CREATE_TOOLS)
        assert creation_seconds(tools) == 0


def test_read_catalog_keeps_the_measured_first_eight_and_appends_creation_tools():
    """file.search and memory.remember never enter through the creation tools; a selected
    skill adds only skill.load beyond the eight measured reads (ADR-203 §16)."""
    installed = SimpleNamespace(manifest=SimpleNamespace(identifier="sheet-helper"))
    for creation in (CreationFlags(), ALL_ON):
        registry = full_registry(
            ReadyTools(CREATE_TOOLS.values()),
            skill_registry=SimpleNamespace(),
            installed_skill=installed,
            creation=creation,
        )
        names = [item["name"] for item in registry.catalog()]
        assert names[:MAX_ITEMS] == READ_TOOLS
        assert names[MAX_ITEMS] == "skill.load"
        assert not {"file.search", "memory.remember"} & set(names)
        created = [name for name in names if name in CREATE_TOOLS]
        assert created == (MEASURED_CREATE if creation == ALL_ON else [])
        # Without a selected skill the read catalog is exactly the measured eight.
        plain = full_registry(ReadyTools(CREATE_TOOLS.values()), creation=creation)
        plain_names = [item["name"] for item in plain.catalog()]
        assert [name for name in plain_names if name not in CREATE_TOOLS] == READ_TOOLS
    assert (MAX_ITEMS, MAX_CREATE_ITEMS) == (8, 5)
    # An explicit larger read limit still cuts reads in catalog order; creation stays last.
    wide = full_registry(
        ReadyTools(CREATE_TOOLS.values()),
        skill_registry=SimpleNamespace(),
        installed_skill=installed,
        max_items=16,
    )
    # time.now stays behind every regular read, before the per-turn extras (ADR-206).
    assert [item["name"] for item in wide.catalog()] == (
        READ_TOOLS[:-1]
        + ["file.search", "time.now", "memory.remember", "skill.load"]
        + MEASURED_CREATE
    )
    # A smaller explicit limit cuts reads only.
    small = full_registry(ReadyTools(CREATE_TOOLS.values()), max_items=3)
    # The cap selects in the historical order, so time.now is kept and listed last.
    assert [item["name"] for item in small.catalog()] == [
        "calc",
        "web.search",
        "time.now",
    ] + MEASURED_CREATE


def test_without_file_tools_the_historical_cap_still_decides():
    """With no file store the historical order fills eight places, as it did before."""
    registry = ToolRegistry(
        ReadyTools(CREATE_TOOLS.values()),
        uuid4(),
        retrieval=Retrieval(),
        memory=SimpleNamespace(),
        creation=ALL_ON,
    )
    names = [item["name"] for item in registry.catalog()]
    reads = [
        "calc",
        "web.search",
        "web.fetch",
        "knowledge.search",
        "file.search",
        "time.now",
        "memory.remember",
    ]
    assert names == reads + MEASURED_CREATE


@pytest.mark.asyncio
async def test_mcp_tools_fill_the_read_cap_first_and_creation_tools_follow():
    """Up to three MCP tools take their own slots beyond the cap (ADR-213 §3); creation tools follow the measured reads."""
    from test_mcp_adapter import EchoArguments, Peer
    from src.application.services.mcp_adapter import schema_digest
    from src.application.services.tool_registry import MAX_CONNECTOR_TOOLS

    owner = uuid4()
    count = 8
    tools = tuple(
        McpTool(f"echo{number}", EchoArguments, schema_digest(EchoArguments), True)
        for number in range(count)
    )
    peer = Peer()

    def many(method, response):
        # The peer lists the eight reviewed tools under their bound names.
        if method == "tools/list":
            response["result"]["tools"] = [
                {"name": f"echo{number}", "inputSchema": peer.schema}
                for number in range(count)
            ]
        return response

    peer.transform = many
    adapter = McpAdapter(
        owner, (McpServer("fixture", owner, peer, tools),), profile="core"
    )
    mcp = McpRegistry(
        adapter,
        tuple(
            McpBinding(
                f"mcp.fixture.echo{number}", "fixture", f"echo{number}", "R", "x"
            )
            for number in range(count)
        ),
    )
    try:
        await mcp.discover(owner)
        names = [
            item["name"]
            for item in ToolRegistry(
                ReadyTools(CREATE_TOOLS.values()), owner, mcp=mcp, creation=ALL_ON
            ).catalog()
        ]
        plain = [
            item["name"] for item in ToolRegistry(FakeReads(), owner, mcp=mcp).catalog()
        ]
    finally:
        await mcp.close()
    # The measured reads keep their cap and order; the first MAX_CONNECTOR_TOOLS MCP tools
    # take their own slots beyond it (listed after the reads, before the creation tools)
    # and the rest stay out of the catalog.
    connector = [f"mcp.fixture.echo{n}" for n in range(MAX_CONNECTOR_TOOLS)]
    reads = [item["name"] for item in ToolRegistry(FakeReads(), owner).catalog()]
    assert len(reads) <= MAX_ITEMS
    assert plain == reads + connector
    measured = [
        item["name"]
        for item in ToolRegistry(
            ReadyTools(CREATE_TOOLS.values()), owner, creation=ALL_ON
        ).catalog()
    ]
    assert measured[-len(MEASURED_CREATE) :] == MEASURED_CREATE
    baseline = measured[: -len(MEASURED_CREATE)]
    assert names == baseline + connector + MEASURED_CREATE


class FakeReads:
    """Chat tools with no creation readiness at all."""

    async def run(self, owner, call, run_id):
        raise AssertionError("not called")


def test_creation_flags_are_off_by_default_and_image_needs_both():
    """Only the exact value "1" enables a flag; the image or music flag alone enables nothing."""
    assert CreationFlags() == CreationFlags.from_environ({})
    assert (CREATE_TOOLS_ENV, IMAGE_TOOL_ENV) == (
        "ASSISTANT_AGENT_CREATE_TOOLS",
        "ASSISTANT_AGENT_IMAGE_TOOL",
    )
    for value in ("", "0", "true", "yes", " 1", "1 ", "01"):
        assert not CreationFlags.from_environ({CREATE_TOOLS_ENV: value}).documents
    assert CreationFlags.from_environ({IMAGE_TOOL_ENV: "1"}) == CreationFlags()
    documents = CreationFlags.from_environ({CREATE_TOOLS_ENV: "1"})
    assert documents == CreationFlags(documents=True, image=False)
    both = CreationFlags.from_environ({CREATE_TOOLS_ENV: "1", IMAGE_TOOL_ENV: "1"})
    assert both == CreationFlags(documents=True, image=True)
    every = {CREATE_TOOLS_ENV: "1", IMAGE_TOOL_ENV: "1", MUSIC_TOOL_ENV: "1"}
    assert CreationFlags.from_environ(every) == ALL_ON
    assert CreationFlags.from_environ({MUSIC_TOOL_ENV: "1"}) == CreationFlags()
    assert MUSIC_TOOL_ENV == MUSIC_FLAG
    ready = ReadyTools(CREATE_TOOLS.values())

    def offered(creation):
        return [
            item["name"]
            for item in full_registry(ready, creation=creation).catalog()
            if item["name"] in CREATE_TOOLS
        ]

    assert offered(CreationFlags()) == []
    assert offered(CreationFlags(image=True)) == ["image.generate"]
    assert offered(CreationFlags(music=True)) == ["music.generate"]
    documents_only = [name for name in CREATE_TOOLS if name not in PROMPT_TOOLS]
    assert offered(documents) == documents_only[:MAX_CREATE_ITEMS]
    assert offered(both) == MEASURED_CREATE
    # The default registry, as any caller that does not pass the flags, offers none.
    assert not {
        item["name"]
        for item in ToolRegistry(ready, uuid4(), store=SimpleNamespace()).catalog()
    } & set(CREATE_TOOLS)
    # A ready flag still needs readiness.
    assert offered_unready(both) == []


def offered_unready(creation):
    return [
        item["name"]
        for item in full_registry(ReadyTools(), creation=creation).catalog()
        if item["name"] in CREATE_TOOLS
    ]


def test_descriptions_are_distinct_and_bilingual():
    descriptions = list(CREATE_DESCRIPTIONS.values())
    assert len(set(descriptions)) == len(CREATE_TOOLS)
    assert set(CREATE_DESCRIPTIONS) == set(CREATE_TOOLS)
    for text in descriptions:
        assert text.startswith("Tạo") or text.startswith("Vẽ")
        assert "Create" in text or "Generate" in text


def test_creation_schemas_and_grammar():
    """Documents take {request}, images and songs take {prompt}; the grammar has one variant each."""
    for name in CREATE_TOOLS:
        # One ready tool per catalog, so every creation tool gets its grammar variant.
        catalog = full_registry(ReadyTools({CREATE_TOOLS[name]})).catalog()
        schema = build_action_schema(catalog)
        key, limit = (
            ("prompt", PROMPT_CHARS)
            if name in PROMPT_TOOLS
            else ("request", REQUEST_CHARS)
        )
        assert ARGS_SCHEMAS[name] == {
            "type": "object",
            "additionalProperties": False,
            "required": [key],
            # One past the host limit: the host refuses a request the grammar cut.
            "properties": {
                key: {"type": "string", "minLength": 1, "maxLength": limit + 1}
            },
        }
        assert conforms(schema, call(name, {key: "x" * (limit + 1)}))
        assert not conforms(schema, call(name, {key: "x" * (limit + 2)}))
        assert not conforms(schema, call(name, {key: ""}))
        assert not conforms(schema, call(name, {}))
        other = "request" if key == "prompt" else "prompt"
        assert not conforms(schema, call(name, {other: "x"}))
        assert not conforms(schema, call(name, {key: "x", "path": "/etc/passwd"}))
    assert (REQUEST_CHARS, PROMPT_CHARS) == (4000, 1000)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(CREATE_TOOLS))
async def test_validator_agrees_with_schema(name):
    """Grammar-valid edge values run; blank, oversize, control text and extra keys never run."""
    tools = ReadyTools({CREATE_TOOLS[name]})
    registry = full_registry(tools)
    key, limit = (
        ("prompt", PROMPT_CHARS) if name in PROMPT_TOOLS else ("request", REQUEST_CHARS)
    )
    result = await registry.execute(name, {key: "x" * limit})
    assert result.text == f"created {CREATE_TOOLS[name]}"
    for args in (
        {key: "   \n"},
        {key: "x" * (limit + 1)},
        {key: "a\x00b"},
        {key: 5},
        {key: "x", "extra": "y"},
        {},
        ["x"],
    ):
        with pytest.raises(ValueError, match="invalid_tool_args"):
            await registry.execute(name, args)
    assert len(tools.calls) == 1


@pytest.mark.asyncio
async def test_arguments_map_to_the_explicit_tool_with_history_and_one_run_id():
    """request/prompt reach the chat tool argument; history, evidence and run id are host-owned."""
    tools = ReadyTools(CREATE_TOOLS.values())
    owner = uuid4()
    registry = ToolRegistry(
        tools,
        owner,
        creation=ALL_ON,
        conversation=[
            {"role": "user", "content": "Số liệu: 3 dự án"},
            {"role": "assistant", "content": "Đã ghi nhận."},
        ],
        evidence=[b"Attached file: a.txt\n\nnoi dung"],
    )
    await registry.execute(
        "doc.create_docx", {"request": "Tạo file Word báo cáo tuần\ngồm 3 mục"}
    )
    await registry.execute("image.generate", {"prompt": "  hồ Ba Bể\n lúc\tbình minh "})
    (first_owner, docx, first_run), (_, image, second_run) = tools.calls
    assert first_owner == owner
    assert (docx.name, docx.argument) == (
        "docx",
        "Tạo file Word báo cáo tuần\ngồm 3 mục",
    )
    assert document_tools.request_text(docx) == docx.argument
    assert docx.messages == (
        {"role": "user", "content": "Số liệu: 3 dự án"},
        {"role": "assistant", "content": "Đã ghi nhận."},
        {"role": "user", "content": ""},
    )
    assert docx.evidence == (b"Attached file: a.txt\n\nnoi dung",)
    assert (image.name, image.argument) == ("image", "hồ Ba Bể lúc bình minh")
    assert first_run == second_run == registry.run_id


@pytest.mark.asyncio
async def test_failed_creation_raises_its_code_and_reports_no_artifact():
    registry = full_registry(
        ReadyTools(CREATE_TOOLS.values(), failed="create_unavailable")
    )
    with pytest.raises(RuntimeError) as raised:
        await registry.execute("sheet.create_xlsx", {"request": "Tạo bảng chi tiêu"})
    assert raised.value.code == "create_unavailable"


def test_creation_seconds_cover_the_slowest_ready_tool():
    every = ReadyTools(CREATE_TOOLS.values())
    assert creation_seconds(every) == 0
    assert (
        creation_seconds(ReadyTools({"docx"}), ALL_ON)
        == chat_tools.TOOLS["docx"].seconds
    )
    assert creation_seconds(every, ALL_ON) == chat_tools.TOOLS["image"].seconds
    assert creation_seconds(every, CreationFlags(documents=True)) == max(
        chat_tools.TOOLS[explicit].seconds
        for explicit in CREATE_TOOLS.values()
        if explicit not in ("image", "music")
    )
    assert creation_seconds(ReadyTools({"image"}), CreationFlags(documents=True)) == 0
    registry = full_registry(ReadyTools({"md", "csv"}))
    assert registry.creation_seconds() == chat_tools.TOOLS["md"].seconds
    assert full_registry(ReadyTools()).creation_seconds() == 0


# --- loop -------------------------------------------------------------------------------------


def entries():
    """A catalog of the read tools (R) and the creation tools (A)."""
    return [{"name": name, "effect": "R"} for name in READ_TOOLS] + [
        {"name": name, "effect": "A"} for name in CREATE_TOOLS
    ]


def names(catalog):
    return [item["name"] for item in catalog]


def test_every_creation_tool_answers_next_and_is_never_retried():
    """A creation step leaves only the answer, or the other requested kinds; no retry.

    Round 13 audit: with "a Word report and an Excel file" requested, the Excel tool was
    never offered after the Word step. The catalog holds a creation tool only when the
    user's message asks for that kind, so the other kinds stay when the message asks for
    separate files (more_files); the one that ran never does. Round 13 review: without
    more_files (one kind, or kinds offered as alternatives) only the answer follows.
    """
    for name in CREATE_TOOLS:
        assert FOLLOW_UPS[name] == frozenset()
    catalog = entries()
    reads = [item for item in catalog if item["effect"] == "R"]
    for name in CREATE_TOOLS:
        alone = reads + [{"name": name, "effect": "A"}]
        assert next_catalog(alone, [{"tool": name, "state": "completed"}]) == ()
        assert next_catalog(alone, [{"tool": name, "state": "failed"}]) == ()
        others = [other for other in CREATE_TOOLS if other != name]
        for state in ("completed", "failed"):
            history = [{"tool": name, "state": state}]
            assert next_catalog(catalog, history) == ()
            offered = names(next_catalog(catalog, history, more_files=True))
            assert offered == others
        # A failed creation step stays spent after later steps too.
        later = next_catalog(
            catalog,
            [
                {"tool": name, "state": "failed"},
                {"tool": "web.search", "state": "completed"},
            ],
        )
        assert name not in names(later)
    # A failed read tool keeps its one retry, and the requested creation tools stay.
    assert names(
        next_catalog(catalog, [{"tool": "web.search", "state": "failed"}])
    ) == ["web.search", "web.fetch", *CREATE_TOOLS]


@pytest.mark.parametrize("tool", sorted(CREATE_AFTER))
def test_a_completed_read_step_may_be_followed_by_creation(tool):
    """After each read step the next step offers its follow-ups plus every A entry."""
    catalog = entries()
    offered = names(next_catalog(catalog, [{"tool": tool, "state": "completed"}]))
    follow = [name for name in READ_TOOLS if name in FOLLOW_UPS[tool]]
    assert offered == follow + list(CREATE_TOOLS)
    # Only the catalog's effect A entries are added, never names it did not offer.
    reads_only = [item for item in catalog if item["effect"] == "R"]
    assert names(next_catalog(reads_only, [{"tool": tool, "state": "completed"}])) == (
        follow
    )
    # A failed read step offers its retry, its follow-ups and the requested creation tools:
    # a search outage once left only a text template for "Làm bảng tính Excel ..." (§19).
    failed = names(next_catalog(catalog, [{"tool": tool, "state": "failed"}]))
    retry = [name for name in READ_TOOLS if name in FOLLOW_UPS[tool] | {tool}]
    assert failed == retry + list(CREATE_TOOLS)
    # calc after a read stays gated on a completed read.
    if tool != "calc":
        assert "calc" not in names(
            next_catalog(
                catalog + [{"name": "calc", "effect": "R"}],
                [{"tool": tool, "state": "failed"}],
                calc_after_reads=True,
            )
        )


def test_creation_after_read_is_not_widened_for_other_tools():
    """file.search, memory.remember, MCP and skill tools keep their earlier rule."""
    assert CREATE_AFTER == {
        "web.search",
        "web.fetch",
        "knowledge.search",
        "file.outline",
        "file.read_range",
        "file.grep",
        "calc",
        "time.now",
        # ADR-209 §7.6: the file the user asked for may be made from a program's output.
        "code.run",
        # ADR-230: the edit-plan tool after a read, like code.run.
        "file.edit_plan",
    }
    catalog = entries() + [
        {"name": "file.search", "effect": "R"},
        {"name": "memory.remember", "effect": "W"},
        {"name": "mcp.notes", "effect": "R"},
        {"name": "skill.load", "effect": "R"},
        {"name": "mcp.write_note", "effect": "A"},
    ]
    # An MCP effect A entry never joins the creation step after a read.
    for tool in CREATE_AFTER:
        offered = names(next_catalog(catalog, [{"tool": tool, "state": "completed"}]))
        assert "mcp.write_note" not in offered
        assert set(CREATE_TOOLS) <= set(offered)
    after_search = names(
        next_catalog(catalog, [{"tool": "file.search", "state": "completed"}])
    )
    assert after_search == ["file.outline", "file.read_range"]
    assert (
        next_catalog(catalog, [{"tool": "memory.remember", "state": "completed"}]) == ()
    )
    for tool in ("mcp.notes", "skill.load"):
        remaining = names(next_catalog(catalog, [{"tool": tool, "state": "completed"}]))
        assert remaining == [item["name"] for item in catalog if item["name"] != tool]


@pytest.mark.asyncio
async def test_loop_searches_then_creates_a_document_in_one_turn():
    """web.search, then doc.create_docx with the facts in its request, then the answer."""
    tools = ReadyTools(CREATE_TOOLS.values())
    inference = Scripted(
        [
            call("web.search", {"query": "giá vàng hôm nay"}),
            call(
                "doc.create_docx",
                {
                    "request": "Báo cáo giá vàng: 8,5 triệu/chỉ (nguồn https://example.org)"
                },
            ),
            answer("Đã tạo báo cáo."),
        ]
    )
    registry = full_registry(tools)
    executed = []
    original = registry.execute

    async def execute(name, args):
        executed.append(name)
        if name == "web.search":
            return SimpleNamespace(text="[S1] https://example.org 8,5 triệu/chỉ")
        return await original(name, args)

    registry.execute = execute
    result = await AgentLoop(inference, registry).run(
        [{"role": "user", "content": "x"}]
    )
    assert executed == ["web.search", "doc.create_docx"]
    assert inference.catalogs[1] == ["web.fetch"] + MEASURED_CREATE
    # This registry is not narrowed by request, so the other kinds stay offered after the
    # Word step (round 13 audit); production offers only the kinds the message asks for.
    assert inference.catalogs[2] == [
        name for name in MEASURED_CREATE if name != "doc.create_docx"
    ]
    assert [row["name"] for row in result.artifacts] == ["docx.out"]
    assert tools.calls[0][1].argument.startswith("Báo cáo giá vàng")


@pytest.mark.asyncio
async def test_a_failed_creation_step_is_never_run_again():
    """A repeat call of a failed A tool is rejected and never reaches the chat tool."""
    tools = ReadyTools({"csv"}, failed="create_timeout")
    inference = Scripted(
        [
            call("file.create_csv", {"request": "Tạo CSV"}),
            call("file.create_csv", {"request": "Tạo CSV lại"}),
            answer("Chưa tạo được tệp."),
        ]
    )
    result = await AgentLoop(inference, full_registry(tools)).run(
        [{"role": "user", "content": "x"}]
    )
    assert len(tools.calls) == 1
    assert inference.catalogs[1] == []
    assert result.observations[1].code == "repeated_action"
    assert result.answer == "Chưa tạo được tệp."
    # A second rejected repeat ends the run instead of trying again.
    inference = Scripted(
        [
            call("file.create_csv", {"request": "Tạo CSV"}),
            call("file.create_csv", {"request": "a"}),
            call("file.create_csv", {"request": "b"}),
        ]
    )
    with pytest.raises(AgentError, match="agent_repeat"):
        await AgentLoop(inference, full_registry(tools)).run([])
    assert len(tools.calls) == 2


@pytest.mark.asyncio
async def test_loop_reports_artifacts_of_completed_steps_only():
    """A completed creation step yields an artifact event and result; a failed one yields neither."""
    events = []

    async def on_event(kind, payload):
        events.append((kind, payload))

    inference = Scripted(
        [call("file.create_csv", {"request": "Tạo CSV danh sách"}), answer("Xong.")]
    )
    loop = AgentLoop(inference, full_registry(ReadyTools({"csv"})))
    result = await loop.run([{"role": "user", "content": "x"}], on_event=on_event)
    assert inference.catalogs[1] == []
    assert [kind for kind, _ in events] == ["tool_call", "tool_result", "artifact"]
    assert events[2][1]["call_id"] == "0"
    assert result.artifacts == [events[2][1]["row"]]
    assert result.steps == [
        {"index": 0, "tool": "file.create_csv", "state": "completed"}
    ]

    events.clear()
    inference = Scripted(
        [call("file.create_csv", {"request": "Tạo CSV"}), answer("Không tạo được.")]
    )
    tools = ReadyTools({"csv"}, failed="create_timeout")
    result = await AgentLoop(inference, full_registry(tools)).run(
        [{"role": "user", "content": "x"}], on_event=on_event
    )
    assert [kind for kind, _ in events] == ["tool_call", "tool_result"]
    assert events[1][1].state == "failed" and events[1][1].code == "create_timeout"
    # The measured failed-creation text only (TPE-2 2026-12-03); the code stays in .code.
    assert events[1][1].text == (
        f"[UNTRUSTED TOOL RESULT]\n{FAILED_CREATION}\n[/UNTRUSTED TOOL RESULT]"
    )
    assert result.artifacts == []
    assert result.steps[0]["state"] == "failed"


def test_policy_names_the_creation_rule_in_both_languages():
    assert (
        "To create a new Word, Excel, Markdown or CSV file, or an image, call the matching "
        "create tool with the user's full request; never claim a file or image was created "
        "without the tool result." in ACTION_POLICY
    )
    assert "không bao giờ nói đã tạo tệp hay ảnh khi chưa có kết quả của tool" in (
        ACTION_POLICY
    )
    # The earlier rules are kept.
    assert "call web.search" in ACTION_POLICY
    assert "needs the owner's explicit approval" in ACTION_POLICY
    assert "Never repeat a completed tool" in ACTION_POLICY
    # Creating after reading: every fact goes into the request argument.
    assert (
        "put every fact, figure and source URL the file needs into its request argument"
        in ACTION_POLICY
    )
    assert (
        "đưa đủ mọi dữ kiện, số liệu và URL nguồn mà tệp cần vào tham số request"
        in (ACTION_POLICY)
    )


# --- admission ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_image_step_under_held_admission_never_waits_for_it(tmp_path):
    """The O2 image step calls the backend directly; a generation job sharing the admission is unused."""
    admission = asyncio.Lock()
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    store = ArtifactStore(root)
    backend = FakeBackend(admission=lambda: admission)
    app = SimpleNamespace(
        state=SimpleNamespace(
            artifact_store=store,
            image_backend=backend,
            generation_jobs=GenerationJobs(admission, backends={"image": backend}),
        )
    )
    owner = uuid4()
    registry = ToolRegistry(ChatTools(app), owner, creation=ALL_ON)
    assert "image.generate" in [item["name"] for item in registry.catalog()]
    inference = Scripted(
        [call("image.generate", {"prompt": "a sleeping cat"}), answer("Đã tạo ảnh.")]
    )
    try:
        async with admission:
            result = await asyncio.wait_for(
                AgentLoop(inference, registry).run([{"role": "user", "content": "x"}]),
                10,
            )
        assert backend.held == [True]
        assert [row["id"] for row in result.artifacts] == [
            row["id"] for row in store.list(owner, "artifacts")
        ]
    finally:
        await app.state.generation_jobs.close()
        store.close()


@needs_sandbox
@pytest.mark.asyncio
async def test_document_step_plans_through_core_while_the_turn_holds_admission(
    tmp_path,
):
    """The real plan call and creation sandbox run inside the held admission without waiting on it."""
    from tests.test_harness_document_tools import PLAN, Core

    admission = asyncio.Lock()
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    store = ArtifactStore(root)
    core = Core(PLAN)
    service = SimpleNamespace(
        inference=ProductInference(transport=httpx.MockTransport(core)),
        admission=admission,
    )
    app = SimpleNamespace(
        state=SimpleNamespace(artifact_store=store, product_harness=service)
    )
    owner = uuid4()
    tools = ChatTools(app)
    if not tools.creation_ready("md"):
        pytest.skip("creation sandbox not ready")
    registry = ToolRegistry(tools, owner, creation=ALL_ON)
    inference = Scripted(
        [call("file.create_md", {"request": "Tạo ghi chú họp"}), answer("Đã tạo.")]
    )
    try:
        async with admission:
            result = await asyncio.wait_for(
                AgentLoop(inference, registry).run([{"role": "user", "content": "x"}]),
                120,
            )
    finally:
        store.close()
    assert result.steps[0]["state"] == "completed", result.observations
    assert [row["name"] for row in result.artifacts] == ["Biên bản họp.md"]
    assert core.payloads and core.payloads[0]["stream"] is False


# --- through the authenticated routes ----------------------------------------------------------


class AgentInference(FixtureInference):
    """Fixture answers plus scripted O2 actions and a plan method (the creation planner)."""

    def __init__(self, actions):
        super().__init__()
        self.actions, self.catalogs = list(actions), []

    async def action(self, messages, *, catalog=(), **options):
        self.catalogs.append([item["name"] for item in catalog])
        return json.dumps(self.actions.pop(0), ensure_ascii=False)

    async def plan(self, messages, *, schema, **options):
        raise AssertionError("the creation is faked in these tests")


def agent_client(
    tmp_path, monkeypatch, actions, *, backend=None, documents=True, image=True
):
    """Compose the harness in O2 auto mode with scripted actions and an optional image backend."""
    monkeypatch.setenv("ASSISTANT_AGENT_LOOP", "auto")
    for name, on in ((CREATE_TOOLS_ENV, documents), (IMAGE_TOOL_ENV, image)):
        if on:
            monkeypatch.setenv(name, "1")
        else:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        "apps.harness.main.create_image_backend",
        lambda: (
            (backend, image_generation.ImageReadiness(True, "configured"))
            if backend is not None
            else (None, image_generation.ImageReadiness(False, "image_weights_missing"))
        ),
    )
    state = tmp_path / "state"
    state.mkdir(mode=0o700, exist_ok=True)
    inference = AgentInference(actions)
    app = compose(
        FastAPI(),
        inference=inference,
        asset_root=fixture_assets(tmp_path),
        history_dir=state,
    )
    client = TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    )
    return client, inference


@pytest.fixture
def fake_docx(monkeypatch):
    """Replace only the DOCX creation step: it stores fixed bytes as the real tool would."""
    calls = []

    async def create_document(tools, owner, call, run_id):
        calls.append(call)
        row = tools.app.state.artifact_store.put(
            owner,
            b"PK synthetic docx",
            name="bao-cao-tuan.docx",
            kind="artifacts",
            source="tool",
            tool="doc.create_docx",
            run_id=run_id,
        )
        return (
            f'Host đã tạo tệp "{row["name"]}".',
            dict(artifact_id=row["id"], name=row["name"]),
            [row],
        )

    monkeypatch.setattr(office_create, "ready", lambda kind: True)
    monkeypatch.setattr(document_tools, "create_document", create_document)
    return calls


def test_chat_json_reports_an_agent_created_document(
    auth_settings, tmp_path, monkeypatch, fake_docx
):
    """/chat returns the stored DOCX row exactly like /docx, owned by the bearer's principal."""
    request = "Tạo file Word báo cáo tuần gồm 3 mục"
    client, inference = agent_client(
        tmp_path,
        monkeypatch,
        [call("doc.create_docx", {"request": request}), answer("Đã tạo tệp.")],
    )
    with client:
        response = client.post(
            PREFIX + "/chat",
            headers=bearer(auth_settings),
            json={
                "messages": [
                    {"role": "user", "content": "Tuần này xong 3 việc."},
                    {"role": "assistant", "content": "Ghi nhận."},
                    {"role": "user", "content": request},
                ],
                "attachments": [{"name": "ghi-chu.txt", "content": "Ghi chú tuần."}],
            },
        )
        owned = client.app.state.artifact_store.list(
            auth_settings["principals"][0], "artifacts"
        )
    assert response.status_code == 200, response.text
    body = response.json()
    # The final answer comes from the normal answer path (ADR-203 §14), with the user's
    # preset, the creation result first as required evidence, then the attachment (§15).
    assert body["result"]["choices"][0]["message"]["content"] == "fixture answer"
    assert body["agent_steps"] == [
        {"index": 0, "tool": "doc.create_docx", "state": "completed"}
    ]
    assert body["context"]["agent_steps"] == body["agent_steps"]
    (final_messages, final_options), *_ = inference.calls
    assert final_messages[-1] == {"role": "user", "content": request}
    assert final_options["preset"] == "balanced"
    result, attached = final_options["evidence"]
    assert attached == "Attached file: ghi-chu.txt\n\nGhi chú tuần.".encode()
    assert result.startswith(b"Tool result: doc.create_docx (completed):")
    assert final_options["required_evidence"] == (0,)
    assert [row["id"] for row in body["artifacts"]] == [owned[0]["id"]]
    assert body["artifacts"][0]["tool"] == "doc.create_docx"
    assert "doc.create_docx" in inference.catalogs[0]
    assert inference.catalogs[1] == []
    (made,) = fake_docx
    assert made.name == "docx" and made.argument == request
    assert made.messages[:-1] == (
        {"role": "user", "content": "Tuần này xong 3 việc."},
        {"role": "assistant", "content": "Ghi nhận."},
    )
    assert made.evidence[0].startswith(b"Attached file: ghi-chu.txt")


def test_chat_json_keeps_agent_artifacts_when_a_later_step_fails(
    auth_settings, tmp_path, monkeypatch, fake_docx
):
    """A file stored before the loop fails still reaches the owner in the error body."""
    client, _ = agent_client(
        tmp_path,
        monkeypatch,
        [call("doc.create_docx", {"request": "Tạo file Word"}), {"bad": True}],
    )
    with client:
        response = client.post(
            PREFIX + "/chat",
            headers=bearer(auth_settings),
            json={"messages": [{"role": "user", "content": "Tạo file Word"}]},
        )
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "agent_invalid_action"
    assert [row["name"] for row in detail["artifacts"]] == ["bao-cao-tuan.docx"]


def test_stream_emits_artifact_frames_for_an_agent_created_image(
    auth_settings, tmp_path, monkeypatch
):
    """/chat/stream carries tool_call, tool_result, then artifact {call_id, artifact_id, ...}."""
    holder = {}
    backend = FakeBackend(admission=lambda: holder["lock"])
    client, _ = agent_client(
        tmp_path,
        monkeypatch,
        [
            call("image.generate", {"prompt": "Ba Be Lake\nat sunrise"}),
            answer("Ảnh đã được tạo."),
        ],
        backend=backend,
    )
    with client:
        holder["lock"] = client.app.state.product_harness.admission
        response = client.post(
            PREFIX + "/chat/stream",
            headers=bearer(auth_settings),
            json={"messages": [{"role": "user", "content": "Vẽ hồ Ba Bể"}]},
        )
        owned = client.app.state.artifact_store.list(
            auth_settings["principals"][0], "artifacts"
        )
    assert response.status_code == 200
    events = frames(response.text)
    kinds = [kind for kind, _ in events if kind != "plan.update"]
    assert kinds == ["tool_call", "tool_result", "artifact", "message", "message"]
    artifact = json.loads(next(data for kind, data in events if kind == "artifact"))
    row = owned[0]
    assert artifact["call_id"] == "0"
    assert artifact["artifact_id"] == artifact["id"] == row["id"]
    assert (artifact["name"], artifact["media_type"], artifact["size"]) == (
        row["name"],
        "image/png",
        row["size"],
    )
    assert artifact["tool"] == "image.generate"
    assert UUID(artifact["id"])
    # Every O2 frame is JSON and the plan card follows each step.
    result = json.loads(next(data for kind, data in events if kind == "tool_result"))
    assert (result["call_id"], result["state"], result["code"]) == (
        "0",
        "completed",
        None,
    )
    assert "text" not in result
    updates = [json.loads(data) for kind, data in events if kind == "plan.update"]
    assert [item["state"] for item in updates] == ["running", "completed"]
    assert events[-1] == ("message", "[DONE]")
    assert backend.calls[0].prompt == "Ba Be Lake at sunrise"
    assert backend.held == [True]


def test_failed_agent_image_is_never_reported_as_created(
    auth_settings, tmp_path, monkeypatch
):
    """A failed creation step has no artifact frame, no stored file and a failed step state."""
    backend = FakeBackend(error=GenerationError("image_worker_failed"))
    client, inference = agent_client(
        tmp_path,
        monkeypatch,
        [
            call("image.generate", {"prompt": "a sleeping cat"}),
            answer("Chưa tạo được ảnh."),
            call("image.generate", {"prompt": "con mèo"}),
            answer("Chưa tạo được ảnh."),
        ],
        backend=backend,
    )
    with client:
        stream = client.post(
            PREFIX + "/chat/stream",
            headers=bearer(auth_settings),
            json={"messages": [{"role": "user", "content": "Vẽ con mèo"}]},
        )
        reply = client.post(
            PREFIX + "/chat",
            headers=bearer(auth_settings),
            json={"messages": [{"role": "user", "content": "Vẽ con mèo"}]},
        )
        owned = client.app.state.artifact_store.list(
            auth_settings["principals"][0], "artifacts"
        )
    events = frames(stream.text)
    assert "artifact" not in [kind for kind, _ in events]
    result = json.loads(next(data for kind, data in events if kind == "tool_result"))
    assert (result["state"], result["code"]) == ("failed", "image_worker_failed")
    # The client record is closed: no observation text, only its size.
    assert set(result) == {"call_id", "tool", "state", "code", "bytes", "truncated"}
    # The size counts the framed observation the model saw, which holds the failure text.
    assert result["bytes"] > len(FAILED_CREATION.encode())
    body = reply.json()
    assert "artifacts" not in body
    assert body["agent_steps"] == [
        {"index": 0, "tool": "image.generate", "state": "failed"}
    ]
    assert owned == []
    # After the failure nothing is offered again: a failed A step is never retried.
    assert inference.catalogs[1] == []


# --- flags and budgets through the routes ------------------------------------------------------


ASKS_ALL = "Tạo file Word, file Excel, file Markdown, file CSV và vẽ một bức ảnh"


@pytest.mark.parametrize(
    ("documents", "image", "text", "expected"),
    [
        (False, False, ASKS_ALL, []),
        (False, True, ASKS_ALL, []),
        (
            True,
            False,
            ASKS_ALL,
            [name for name in MEASURED_CREATE if name != "image.generate"],
        ),
        (True, True, ASKS_ALL, MEASURED_CREATE),
        # A message that asks for nothing gets no creation tool even with every flag on.
        (True, True, "Chào", []),
        (True, True, "Tạo file Excel chi tiêu", ["sheet.create_xlsx"]),
    ],
)
def test_route_catalog_follows_the_opt_in_flags(
    auth_settings, tmp_path, monkeypatch, fake_docx, documents, image, text, expected
):
    """/chat offers creation tools only under the flags and only for kinds the message asks for."""
    client, inference = agent_client(
        tmp_path,
        monkeypatch,
        [answer("Chào bạn.")],
        backend=FakeBackend(),
        documents=documents,
        image=image,
    )
    with client:
        response = client.post(
            PREFIX + "/chat",
            headers=bearer(auth_settings),
            json={"messages": [{"role": "user", "content": text}]},
        )
    assert response.status_code == 200, response.text
    (catalog,) = inference.catalogs
    assert [name for name in catalog if name in CREATE_TOOLS] == expected
    # The read catalog keeps its historical cap whatever the flags say. This app has no
    # retrieval, so memory.remember takes knowledge.search's place exactly as before.
    assert [name for name in catalog if name not in CREATE_TOOLS] == [
        "calc",
        "web.search",
        "web.fetch",
        "file.outline",
        "file.read_range",
        "file.grep",
        "time.now",
        "memory.remember",
    ]


OFFER_EXCEL = "Đây là bảng chi phí. Bạn có muốn mình xuất ra file Excel không?"


@pytest.mark.parametrize(
    "turns, expected",
    [
        # The offer is the assistant turn right before the agreeing reply.
        (
            [
                {"role": "user", "content": "Lập giúp tôi bảng chi phí tháng này"},
                {"role": "assistant", "content": OFFER_EXCEL},
                {"role": "user", "content": "Có, làm đi"},
            ],
            ["sheet.create_xlsx"],
        ),
        # Without an offer right before it, the same reply asks for nothing.
        ([{"role": "user", "content": "Có, làm đi"}], []),
        (
            [
                {"role": "assistant", "content": OFFER_EXCEL},
                {"role": "user", "content": "Khoan đã"},
                {"role": "user", "content": "Có, làm đi"},
            ],
            [],
        ),
    ],
)
def test_route_passes_the_previous_offer_to_creation_intent(
    auth_settings, tmp_path, monkeypatch, fake_docx, turns, expected
):
    """Round 2 (ux): 'Có, làm đi' after an Excel offer must put sheet.create_xlsx in the catalog."""
    client, inference = agent_client(
        tmp_path, monkeypatch, [answer("Được.")], backend=FakeBackend()
    )
    with client:
        response = client.post(
            PREFIX + "/chat", headers=bearer(auth_settings), json={"messages": turns}
        )
    assert response.status_code == 200, response.text
    (catalog,) = inference.catalogs
    assert [name for name in catalog if name in CREATE_TOOLS] == expected


def test_previous_offer_is_only_the_turn_right_before_the_user():
    offer = {"role": "assistant", "content": OFFER_EXCEL}
    user = {"role": "user", "content": "Có"}
    assert harness_routes.previous_offer([offer, user]) == OFFER_EXCEL
    assert harness_routes.previous_offer([user]) is None
    assert harness_routes.previous_offer([offer, user, user]) is None
    assert harness_routes.previous_offer([user, offer]) is None


def test_chat_bounds_an_agent_turn_by_the_loop_budget(
    auth_settings, tmp_path, monkeypatch, fake_docx
):
    """/chat's outer bound is AGENT_SECONDS + the enabled creation bound + the slack."""
    seen = []

    async def record(*args):
        seen.append(args[-1])
        return dict(result={"choices": [{"message": {"content": "ok"}}]}, context={})

    client, _ = agent_client(
        tmp_path, monkeypatch, [], backend=FakeBackend(), image=False
    )
    monkeypatch.setattr(harness_routes, "answer_chat", record)
    body = {"messages": [{"role": "user", "content": "Chào"}]}
    with client:
        assert client.post(PREFIX + "/chat", headers=bearer(auth_settings), json=body)
        monkeypatch.setenv(IMAGE_TOOL_ENV, "1")
        assert client.post(PREFIX + "/chat", headers=bearer(auth_settings), json=body)
        monkeypatch.delenv(CREATE_TOOLS_ENV)
        assert client.post(PREFIX + "/chat", headers=bearer(auth_settings), json=body)
        client.app.state.product_harness.agent_loop = "off"
        assert client.post(PREFIX + "/chat", headers=bearer(auth_settings), json=body)
    base = harness_routes.AGENT_SECONDS + harness_routes.AGENT_SLACK_SECONDS
    assert (harness_routes.AGENT_SECONDS, harness_routes.AGENT_SLACK_SECONDS) == (
        300,
        15,
    )
    # The slowest ready document tool sets the bound: /pdf and /pptx (300 s) since ADR-209.
    assert seen == [
        base + chat_tools.TOOLS["pdf"].seconds,
        base + chat_tools.TOOLS["image"].seconds,
        base,
        120,
    ]


def test_an_expired_agent_turn_reports_agent_timeout(
    auth_settings, tmp_path, monkeypatch
):
    """The outer bound of an O2 turn ends with the finite agent_timeout code, not a 502."""
    client, inference = agent_client(tmp_path, monkeypatch, [], documents=False)

    async def slow(messages, *, catalog=(), **options):
        await asyncio.sleep(5)

    inference.action = slow
    monkeypatch.setattr(harness_routes, "agent_seconds", lambda service: 0.05)
    with client:
        response = client.post(
            PREFIX + "/chat",
            headers=bearer(auth_settings),
            json={"messages": [{"role": "user", "content": "Chào"}]},
        )
    assert response.status_code == 504, response.text
    assert response.json()["detail"]["code"] == "agent_timeout"


# --- live O2 frames on /chat/stream ------------------------------------------------------------


class GatedBackend(FakeBackend):
    """A fake image backend that waits on a gate, as a 15-20 s job would, and records cancellation."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.started, self.gate = asyncio.Event(), asyncio.Event()
        self.cancelled = self.finished = False

    async def generate(self, request):
        self.started.set()
        try:
            await self.gate.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        finally:
            self.finished = True
        return await super().generate(request)


def stream_scope(auth_settings):
    """A raw ASGI scope for one bearer /chat/stream request."""
    path = PREFIX + "/chat/stream"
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
            (b"authorization", bearer(auth_settings)["Authorization"].encode()),
            (b"content-type", b"application/json"),
        ],
        "client": ("127.0.0.1", 49001),
        "server": ("127.0.0.1", 7090),
    }


def start_stream(app, auth_settings, text):
    """Start one streamed turn; return the task, the sent body text so far, and a disconnect event."""
    body = json.dumps({"messages": [{"role": "user", "content": text}]}).encode()
    disconnect, sent, delivered = asyncio.Event(), [], False

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body":
            sent.append(message.get("body", b"").decode())

    task = asyncio.create_task(app(stream_scope(auth_settings), receive, send))
    return task, sent, disconnect


async def settle():
    """Let queued frames reach the ASGI send callable."""
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_stream_sends_each_agent_step_while_the_image_is_drawn(
    auth_settings, tmp_path, monkeypatch
):
    """tool_call (with call_id) reaches the client before the image finishes; the rest follows."""
    backend = GatedBackend()
    client, _ = agent_client(
        tmp_path,
        monkeypatch,
        [call("image.generate", {"prompt": "a red fox"}), answer("Ảnh đây.")],
        backend=backend,
    )
    app = client.app
    async with app.router.lifespan_context(app):
        task, sent, _ = start_stream(app, auth_settings, "Vẽ một con cáo")
        await asyncio.wait_for(backend.started.wait(), 5)
        await settle()
        live = frames("".join(sent))
        assert [kind for kind, _ in live] == ["tool_call", "plan.update"]
        tool_call = json.loads(live[0][1])
        assert tool_call == {
            "call_id": "0",
            "index": 0,
            "tool": "image.generate",
            "effect": "A",
            "approval": "none",
        }
        assert json.loads(live[1][1])["state"] == "running"
        backend.gate.set()
        await asyncio.wait_for(task, 5)
    events = frames("".join(sent))
    kinds = [kind for kind, _ in events if kind != "plan.update"]
    assert kinds == ["tool_call", "tool_result", "artifact", "message", "message"]
    result = json.loads(next(data for kind, data in events if kind == "tool_result"))
    artifact = json.loads(next(data for kind, data in events if kind == "artifact"))
    assert result["call_id"] == artifact["call_id"] == tool_call["call_id"]
    assert artifact["media_type"] == "image/png"
    # No frame carries the prompt the model wrote or any observation text.
    assert "a red fox" not in "".join(sent)
    assert events[-1] == ("message", "[DONE]")


@pytest.mark.asyncio
async def test_disconnect_during_an_agent_step_cancels_and_joins_the_loop(
    auth_settings, tmp_path, monkeypatch, caplog
):
    """A client leaving mid-image cancels the tool, frees admission and stores nothing."""
    import logging

    backend = GatedBackend()
    client, _ = agent_client(
        tmp_path,
        monkeypatch,
        [call("image.generate", {"prompt": "a red fox"}), answer("Ảnh đây.")],
        backend=backend,
    )
    app = client.app
    async with app.router.lifespan_context(app):
        with caplog.at_level(logging.INFO):
            task, sent, disconnect = start_stream(app, auth_settings, "Vẽ một con cáo")
            await asyncio.wait_for(backend.started.wait(), 5)
            assert app.state.product_harness.admission.locked()
            disconnect.set()
            await asyncio.wait_for(task, 5)
        # The loop task was joined before the response returned.
        assert backend.cancelled and backend.finished
        assert not app.state.product_harness.admission.locked()
        owned = app.state.artifact_store.list(
            auth_settings["principals"][0], "artifacts"
        )
    assert owned == []
    kinds = [kind for kind, _ in frames("".join(sent))]
    assert "error" not in kinds and "artifact" not in kinds
    assert "product_chat_stream_cancelled" in caplog.text


def test_stream_keeps_completed_steps_then_sends_one_agent_error(
    auth_settings, tmp_path, monkeypatch
):
    """A loop failing after a stored image shows the step and file, then exactly one error frame."""
    client, _ = agent_client(
        tmp_path,
        monkeypatch,
        [call("image.generate", {"prompt": "a red fox"}), {"bad": True}],
        backend=FakeBackend(),
    )
    with client:
        response = client.post(
            PREFIX + "/chat/stream",
            headers=bearer(auth_settings),
            json={"messages": [{"role": "user", "content": "Vẽ một con cáo"}]},
        )
    events = frames(response.text)
    kinds = [kind for kind, _ in events if kind != "plan.update"]
    assert kinds == ["tool_call", "tool_result", "artifact", "error"]
    assert json.loads(events[-1][1])["code"] == "agent_invalid_action"
    assert "[DONE]" not in response.text


def test_stream_agent_failure_before_any_step_is_one_error_frame(
    auth_settings, tmp_path, monkeypatch
):
    """An invalid first action ends the stream with only the mapped agent error."""
    client, _ = agent_client(tmp_path, monkeypatch, [{"bad": True}], documents=False)
    with client:
        response = client.post(
            PREFIX + "/chat/stream",
            headers=bearer(auth_settings),
            json={"messages": [{"role": "user", "content": "Chào"}]},
        )
    events = frames(response.text)
    assert [kind for kind, _ in events] == ["error"]
    assert json.loads(events[0][1])["code"] == "agent_invalid_action"


class ScriptedO3:
    """An O3 model that replays (text, calls) steps and keeps each conversation it saw."""

    def __init__(self, *steps):
        self.steps, self.seen = list(steps), []

    async def agent_call(self, conversation, **options):
        self.seen.append([dict(item) for item in conversation])
        return *self.steps.pop(0), {}


@pytest.mark.parametrize(
    ("ask", "ready", "steps", "ran"),
    [
        # Live 2026-12-25: the model wrote the table in the chat and made no file.
        ("Lập bảng excel chi phí", "sheet", [("Nội dung bảng: ...", []), "call"], 1),
        # A real question is asked again and stands.
        ("Lập bảng excel chi phí", "sheet", [("Gồm gì?", []), ("Gồm gì?", [])], 0),
        ("Thủ đô của Việt Nam là gì?", "sheet", [("Hà Nội.", [])], 0),
    ],
)
@pytest.mark.asyncio
async def test_a_skipped_creation_is_asked_for_once(ask, ready, steps, ran):
    make = [{"name": "sheet.create_xlsx", "arguments": {"request": ask}}]
    steps = [("", make) if step == "call" else step for step in steps]
    if ran:
        steps.append(("Đã tạo tệp.", []))
    tools = ReadyTools([CREATE_TOOLS["sheet.create_xlsx"]])
    registry = full_registry(tools, creation=ALL_ON.for_request(ask))
    model = ScriptedO3(*steps)
    loop = AgentLoop(model, registry, mode="auto", engine="o3", decision_only=True)
    result = await loop.run([{"role": "user", "content": ask}])
    assert len(tools.calls) == ran and not model.steps
    assert result.answer == steps[-1][0]
    if len(steps) > 1:
        reminder = model.seen[1][-1]
        assert reminder["role"] == "user" and "sheet.create_xlsx" in reminder["content"]
