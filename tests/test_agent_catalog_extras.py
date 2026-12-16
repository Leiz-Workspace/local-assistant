"""ADR-203 §16: skill.load and memory.remember beyond the measured cap, and calc after reads."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import routes
from apps.harness.inference import build_action_request
from src.application.services.agent_loop import (
    CALC_AFTER,
    CREATE_AFTER,
    FOLLOW_UPS,
    AgentLoop,
    build_action_schema,
    next_catalog,
)
from src.application.services.mcp_adapter import McpAdapter, McpServer, McpTool
from src.application.services.mcp_registry import McpBinding, McpRegistry
from src.application.services.tool_registry import (
    ARGS_SCHEMAS,
    CREATE_TOOLS,
    EXTRA_ITEMS,
    MAX_CONNECTOR_TOOLS,
    MAX_ITEMS,
    CreationFlags,
    ToolRegistry,
)
from tests.test_agent_create_tools import (
    ALL_ON,
    MEASURED_CREATE,
    READ_TOOLS,
    ReadyTools,
    Retrieval,
    agent_client,
    answer,
    call,
    full_registry,
)
from src.application.services.harness_memory import HarnessMemoryStore
from src.application.services.memory_policy import MemoryTurn
from tests.test_agent_turn_context import chat_body, record_actions
from tests.test_product_harness import PREFIX, bearer

SKILL = SimpleNamespace(manifest=SimpleNamespace(identifier="sheet-helper"))
# The measured step-0 catalog of a production turn with file tools, retrieval and memory;
# ADR-206 lists time.now after the other reads without changing the set.
MEASURED = [
    ("calc", "R"),
    ("web.search", "R"),
    ("web.fetch", "R"),
    ("knowledge.search", "R"),
    ("file.outline", "R"),
    ("file.read_range", "R"),
    ("file.grep", "R"),
    ("time.now", "R"),
]


def entries(registry):
    return [(item["name"], item["effect"]) for item in registry.catalog()]


def names(catalog):
    return [item["name"] for item in catalog]


class AppRetrieval(Retrieval):
    """Retrieval stub for app state: present (so knowledge.search is offered), never called."""

    async def shutdown(self):
        return None


# --- the step-0 catalog ------------------------------------------------------------------------


@pytest.mark.parametrize("creation", [CreationFlags(), ALL_ON])
def test_turn_without_skill_or_memory_intent_keeps_the_measured_catalog(creation):
    """No selected skill and no memory intent: exactly the measured eight, then creation."""
    tools = ReadyTools(CREATE_TOOLS.values())
    for registry in (
        full_registry(tools, creation=creation),
        full_registry(tools, creation=creation, memory_requested=False),
        # A skill registry without a selected skill adds nothing.
        full_registry(tools, creation=creation, skill_registry=SimpleNamespace()),
        # Only the exact True counts as a memory request.
        full_registry(tools, creation=creation, memory_requested="yes"),
        full_registry(tools, creation=creation, memory_requested=1),
    ):
        catalog = entries(registry)
        reads = [item for item in catalog if item[0] not in CREATE_TOOLS]
        assert reads == MEASURED
        created = [name for name, _ in catalog if name in CREATE_TOOLS]
        assert created == (MEASURED_CREATE if creation == ALL_ON else [])
    # Full entries (descriptions and argument schemas too) are unchanged by the new keyword.
    assert (
        full_registry(tools).catalog()
        == full_registry(tools, memory_requested=False).catalog()
    )


def test_without_file_tools_memory_and_skill_keep_their_measured_places():
    """With no file store both fit under the cap already and never take an extra place."""
    plain = ToolRegistry(
        ReadyTools(), uuid4(), retrieval=Retrieval(), memory=SimpleNamespace()
    )
    measured = [
        "calc",
        "web.search",
        "web.fetch",
        "knowledge.search",
        "file.search",
        "time.now",
        "memory.remember",
    ]
    assert names(plain.catalog()) == measured
    asked = ToolRegistry(
        ReadyTools(),
        uuid4(),
        retrieval=Retrieval(),
        memory=SimpleNamespace(),
        memory_requested=True,
        skill_registry=SimpleNamespace(),
        installed_skill=SKILL,
    )
    assert names(asked.catalog()) == measured + ["skill.load"]
    assert len(asked.catalog()) == MAX_ITEMS


def test_selected_skill_offers_skill_load_beyond_the_cap():
    """skill.load takes one place after the measured eight and before creation tools."""
    registry = full_registry(
        ReadyTools(CREATE_TOOLS.values()),
        skill_registry=SimpleNamespace(),
        installed_skill=SKILL,
    )
    catalog = registry.catalog()
    assert entries(registry)[:MAX_ITEMS] == MEASURED
    assert names(catalog)[MAX_ITEMS:] == ["skill.load"] + MEASURED_CREATE
    (skill,) = [item for item in catalog if item["name"] == "skill.load"]
    assert skill["effect"] == "R"
    # The grammar admits only the selected skill's identifier.
    assert skill["args"]["properties"] == {"name": {"const": "sheet-helper"}}
    # The step grammar and the skill catalog hint offer it.
    content, schema, _ = build_action_request(
        [{"role": "user", "content": "Dùng kỹ năng"}],
        catalog=catalog,
        skill_catalog=[{"name": "sheet-helper", "description": "Bảng tính"}],
    )
    assert "use skill.load to disclose a body" in content[-1]["content"]
    assert schema == build_action_schema(catalog)
    assert "skill.load" in str(schema)


def test_skill_load_needs_both_the_registry_and_a_selected_skill():
    for kwargs in (
        {"installed_skill": SKILL},
        {"skill_registry": SimpleNamespace()},
        {"skill_registry": SimpleNamespace(), "installed_skill": None},
    ):
        registry = full_registry(ReadyTools(), **kwargs)
        assert "skill.load" not in names(registry.catalog())


def test_memory_intent_offers_memory_remember_beyond_the_cap():
    """memory.remember keeps effect W and its approved=false grammar."""
    registry = full_registry(ReadyTools(), memory_requested=True)
    catalog = registry.catalog()
    assert entries(registry) == MEASURED + [("memory.remember", "W")]
    assert catalog[-1]["args"] == ARGS_SCHEMAS["memory.remember"]
    assert catalog[-1]["args"]["properties"]["approved"] == {"const": False}
    # Without a memory store the intent offers nothing.
    no_store = ToolRegistry(
        ReadyTools(),
        uuid4(),
        retrieval=Retrieval(),
        store=SimpleNamespace(),
        memory_requested=True,
    )
    assert entries(no_store) == MEASURED


def test_skill_and_memory_together_take_two_extra_places_in_a_fixed_order():
    registry = full_registry(
        ReadyTools(CREATE_TOOLS.values()),
        memory_requested=True,
        skill_registry=SimpleNamespace(),
        installed_skill=SKILL,
    )
    assert names(registry.catalog()) == (
        READ_TOOLS + list(EXTRA_ITEMS) + MEASURED_CREATE
    )
    assert EXTRA_ITEMS == ("memory.remember", "skill.load")


def test_extra_places_never_widen_a_smaller_explicit_cap_beyond_themselves():
    registry = full_registry(
        ReadyTools(),
        max_items=3,
        memory_requested=True,
        skill_registry=SimpleNamespace(),
        installed_skill=SKILL,
    )
    # The cap still selects in the historical order (time.now, calc, web.search); only
    # the listing puts time.now behind the other reads (ADR-206).
    assert names(registry.catalog()) == ["calc", "web.search", "time.now"] + list(
        EXTRA_ITEMS
    )


@pytest.mark.asyncio
async def test_mcp_tools_take_their_own_slots_after_the_reads_and_extras():
    """Eight MCP tools offered: three join beyond the cap (ADR-213 §3) after the reads and extras."""
    from test_mcp_adapter import EchoArguments, Peer
    from src.application.services.mcp_adapter import schema_digest

    owner = uuid4()
    tools = tuple(
        McpTool(f"echo{number}", EchoArguments, schema_digest(EchoArguments), True)
        for number in range(8)
    )
    peer = Peer()

    def many(method, response):
        if method == "tools/list":
            response["result"]["tools"] = [
                {"name": f"echo{number}", "inputSchema": peer.schema}
                for number in range(8)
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
            for number in range(8)
        ),
    )
    try:
        await mcp.discover(owner)
        plain = names(ToolRegistry(ReadyTools(), owner, mcp=mcp).catalog())
        extra = names(
            ToolRegistry(
                ReadyTools(),
                owner,
                mcp=mcp,
                memory=SimpleNamespace(),
                memory_requested=True,
                skill_registry=SimpleNamespace(),
                installed_skill=SKILL,
            ).catalog()
        )
    finally:
        await mcp.close()
    connector = [f"mcp.fixture.echo{n}" for n in range(MAX_CONNECTOR_TOOLS)]
    reads = names(ToolRegistry(ReadyTools(), owner).catalog())
    with_extras = names(
        ToolRegistry(
            ReadyTools(),
            owner,
            memory=SimpleNamespace(),
            memory_requested=True,
            skill_registry=SimpleNamespace(),
            installed_skill=SKILL,
        ).catalog()
    )
    # No measured read is displaced and the per-turn extras keep their places: the
    # connector slots come after both, and the five other MCP tools stay out.
    assert plain == reads + connector
    assert with_extras == reads + list(EXTRA_ITEMS)
    assert extra == with_extras + connector


# --- memory.remember keeps its catalog entry and saves with host effect M (ADR-207) --------


@pytest.mark.asyncio
async def test_a_memory_call_saves_at_once_with_host_effect_m(tmp_path):
    memory = HarnessMemoryStore(tmp_path)
    owner = uuid4()
    registry = ToolRegistry(
        ReadyTools(),
        owner,
        retrieval=Retrieval(),
        store=SimpleNamespace(),
        memory=memory,
        memory_requested=True,
        memory_turn=MemoryTurn(
            owner,
            None,
            None,
            user_texts=("Hãy nhớ giúp mình là mình thích trà xanh.",),
        ),
    )
    spec = registry.get("memory.remember")
    assert (spec.effect, spec.host_effect) == ("W", "M")
    assert registry.catalog()[-1]["effect"] == "W"

    class Scripted:
        def __init__(self):
            self.queue = [
                {
                    "action": {
                        "call": {
                            "tool": "memory.remember",
                            "args": {"text": "Mình thích trà xanh.", "approved": False},
                        }
                    }
                },
                {"action": {"answer": {"text": "Đã lưu."}}},
            ]

        async def action(self, messages, **options):
            return self.queue.pop(0)

    result = await AgentLoop(Scripted(), registry).run(
        [{"role": "user", "content": "Hãy nhớ giúp mình là mình thích trà xanh."}]
    )
    assert [(step["tool"], step["state"]) for step in result.steps] == [
        ("memory.remember", "completed")
    ]
    (entry,) = memory.view(owner).entries
    assert (entry["text"], entry["origin"]) == ("Mình thích trà xanh.", "explicit")
    assert result.observations[0].memory["type"] == "saved"


# --- the route passes the user's own memory intent ---------------------------------------------


def test_latest_user_text_reads_only_a_final_user_turn():
    assert routes.latest_user_text([]) == ""
    assert routes.latest_user_text([{"role": "user", "content": "Hãy nhớ"}]) == (
        "Hãy nhớ"
    )
    assert (
        routes.latest_user_text(
            [
                {"role": "user", "content": "Hãy nhớ giúp mình"},
                {"role": "assistant", "content": "Được."},
            ]
        )
        == ""
    )
    assert routes.latest_user_text([{"role": "user", "content": None}]) == ""


@pytest.mark.parametrize(
    "text, offered",
    [
        ("Hãy nhớ giúp mình là mình thích trà xanh.", True),
        ("Please remember that I prefer metric units.", True),
        ("Bạn có nhớ mình thích gì không?", False),
        ("Đọc nguồn", False),
        # Shapes that look like a request but are not (round-4 review): the measured
        # catalog must stay.
        ("Bài hát 'Hãy nhớ tên anh' của ai", False),
        ("Hãy nhớ giúp mình tên bài hát đó là gì", False),
        ("Dịch sang tiếng Anh: Hãy nhớ mang ô", False),
        ("Ông ấy nhờ tôi nhớ giúp số điện thoại", False),
        ("Mẹo nhớ giúp học từ vựng nhanh", False),
        ("Remember me when I'm gone lyrics", False),
    ],
)
def test_chat_offers_memory_remember_only_for_the_users_own_memory_intent(
    auth_settings, tmp_path, monkeypatch, text, offered
):
    client, inference = agent_client(tmp_path, monkeypatch, [], documents=False)
    seen = record_actions(inference, [answer("Được."), answer("Đã lưu.")])
    with client:
        # Production has retrieval, so the read catalog is the measured eight.
        client.app.state.retrieval_service = AppRetrieval()
        response = client.post(
            PREFIX + "/chat", headers=bearer(auth_settings), json=chat_body(text)
        )
    assert response.status_code == 200, response.text
    if offered:
        # The model answered, so the host calls memory.remember itself (ADR-203 §16); it
        # saves at once with Undo (ADR-207 §7.3).
        (step,) = response.json()["agent_steps"]
        assert (step["tool"], step["state"]) == ("memory.remember", "completed")
        (event,) = response.json()["memory_events"]
        assert event["type"] == "saved" and event["undoable"] is True
    options = seen[0]
    reads = [name for name in options["catalog"] if name not in CREATE_TOOLS]
    if offered:
        assert reads == READ_TOOLS + ["memory.remember"]
    else:
        assert reads == READ_TOOLS


def test_chat_memory_intent_without_a_memory_store_offers_nothing(
    auth_settings, tmp_path, monkeypatch
):
    client, inference = agent_client(tmp_path, monkeypatch, [], documents=False)
    seen = record_actions(inference, [answer("Được.")])
    with client:
        client.app.state.memory_store = None
        client.app.state.retrieval_service = AppRetrieval()
        response = client.post(
            PREFIX + "/chat",
            headers=bearer(auth_settings),
            json=chat_body("Hãy nhớ giúp mình là mình thích trà xanh."),
        )
    assert response.status_code == 200, response.text
    (options,) = seen
    assert "memory.remember" not in options["catalog"]
    assert options["catalog"] == READ_TOOLS


def test_chat_memory_call_saves_at_once_and_reports_the_change(
    auth_settings, tmp_path, monkeypatch
):
    """No approval store is involved: the call saves and /chat reports the change (ADR-207)."""
    client, inference = agent_client(tmp_path, monkeypatch, [], documents=False)
    record_actions(
        inference,
        [
            call(
                "memory.remember", {"text": "Mình thích trà xanh.", "approved": False}
            ),
            answer("Đã lưu."),
        ],
    )
    with client:
        client.app.state.retrieval_service = AppRetrieval()
        response = client.post(
            PREFIX + "/chat",
            headers=bearer(auth_settings),
            json=chat_body("Hãy nhớ giúp mình là mình thích trà xanh."),
        )
        view = client.get(PREFIX + "/memory", headers=bearer(auth_settings)).json()
    assert response.status_code == 200, response.text
    reply = response.json()
    (step,) = reply["agent_steps"]
    assert (step["tool"], step["state"]) == ("memory.remember", "completed")
    (event,) = reply["memory_events"]
    assert event["type"] == "saved" and event["origin"] == "explicit"
    assert event["ops"][0]["text"] == "Mình thích trà xanh."
    (entry,) = view["entries"]
    assert entry["text"] == "Mình thích trà xanh." and entry["origin"] == "explicit"
    assert view["proposals"] == []


# --- calc after a completed read ---------------------------------------------------------------


def full_entries():
    return [{"name": name, "effect": "R"} for name in READ_TOOLS] + [
        {"name": name, "effect": "A"} for name in CREATE_TOOLS
    ]


def test_calc_after_set_is_exactly_the_content_reads():
    assert CALC_AFTER == {
        "web.fetch",
        "knowledge.search",
        "file.read_range",
        "file.grep",
    }
    assert CALC_AFTER <= CREATE_AFTER
    # The follow-up graph itself is unchanged, so failed-step catalogs stay as measured.
    assert FOLLOW_UPS["web.fetch"] == frozenset()
    assert FOLLOW_UPS["file.read_range"] == frozenset()
    assert FOLLOW_UPS["file.grep"] == {"file.read_range"}
    assert FOLLOW_UPS["knowledge.search"] == {"file.outline", "file.read_range"}
    assert FOLLOW_UPS["calc"] == frozenset()


@pytest.mark.parametrize("tool", sorted(CALC_AFTER))
def test_each_completed_read_step_offers_calc_only_for_a_computing_request(tool):
    """Offering calc after every read made CORE call it on plain reads (TPE-2 2026-12-04)."""
    reads = [{"name": name, "effect": "R"} for name in READ_TOOLS]
    done = [{"tool": tool, "state": "completed"}]
    measured = [name for name in READ_TOOLS if name in FOLLOW_UPS[tool]]
    assert names(next_catalog(reads, done)) == measured
    offered = names(next_catalog(reads, done, calc_after_reads=True))
    expected = [
        name for name in READ_TOOLS if name in FOLLOW_UPS[tool] or name == "calc"
    ]
    assert offered == expected
    assert "calc" in offered
    # With creation tools, calc is offered alongside them.
    with_create = names(next_catalog(full_entries(), done, calc_after_reads=True))
    assert with_create == expected + list(CREATE_TOOLS)
    assert names(next_catalog(full_entries(), done)) == measured + list(CREATE_TOOLS)


@pytest.mark.parametrize("tool", sorted(CALC_AFTER))
def test_a_failed_read_step_keeps_the_measured_retry_catalog(tool):
    reads = [{"name": name, "effect": "R"} for name in READ_TOOLS]
    offered = names(next_catalog(reads, [{"tool": tool, "state": "failed"}]))
    assert offered == [
        name for name in READ_TOOLS if name in FOLLOW_UPS[tool] or name == tool
    ]
    assert "calc" not in offered
    # A second failure spends the tool; calc still does not join.
    twice = [{"tool": tool, "state": "failed"}] * 2
    assert "calc" not in names(next_catalog(reads, twice))
    assert tool not in names(next_catalog(reads, twice))


@pytest.mark.parametrize(
    "tool", ["web.search", "file.outline", "file.search", "time.now", "memory.remember"]
)
def test_other_completed_steps_do_not_offer_calc(tool):
    catalog = [{"name": name, "effect": "R"} for name in READ_TOOLS + ["file.search"]]
    offered = names(next_catalog(catalog, [{"tool": tool, "state": "completed"}]))
    assert "calc" not in offered


def test_calc_after_a_read_is_followed_by_the_answer_and_never_repeated():
    reads = [{"name": name, "effect": "R"} for name in READ_TOOLS]
    read = {"tool": "file.read_range", "state": "completed"}
    computed = {"tool": "calc", "state": "completed"}
    assert names(next_catalog(reads, [read, computed])) == []
    # A calc already spent earlier in the turn is not offered again after a read.
    assert names(next_catalog(reads, [computed, read])) == []
    # A failed calc keeps its one retry, then is spent.
    failed = {"tool": "calc", "state": "failed"}
    assert names(next_catalog(reads, [read, failed])) == ["calc"]
    assert names(next_catalog(reads, [read, failed, failed])) == []
    # After a calc step creation tools may follow, as before.
    assert names(next_catalog(full_entries(), [read, computed])) == list(CREATE_TOOLS)
    # A catalog without calc never gains it.
    without = [item for item in reads if item["name"] != "calc"]
    assert "calc" not in names(next_catalog(without, [read]))


@pytest.mark.asyncio
async def test_loop_computes_over_what_a_read_step_returned():
    """grep -> calc -> answer runs both tools; the second step's grammar offers calc."""

    class Tools(ReadyTools):
        async def run(self, owner, call, run_id):
            self.calls.append(call.name)
            return SimpleNamespace(
                failed=False, code=None, evidence=b"42", artifacts=()
            )

    class Files:
        def grep(self, reference, pattern, **options):
            return SimpleNamespace(text="dòng 3: 120\ndòng 7: 80")

    actions = [
        call(
            "file.grep",
            {"file_id": "6f1c2b8e-3d4a-4b5c-9d6e-7f8091a2b3c4", "pattern": "khoản"},
        ),
        call("calc", {"expression": "120+80"}),
        answer("200"),
    ]
    catalogs = []

    class Scripted:
        async def action(self, messages, *, catalog=(), **options):
            catalogs.append(names(catalog))
            return actions.pop(0)

    tools = Tools()
    registry = full_registry(tools, creation=CreationFlags())
    registry.file_tools = Files()
    # Production sets this from compute_intent of the user's own message.
    registry.calc_requested = True
    result = await AgentLoop(Scripted(), registry).run(
        [{"role": "user", "content": "Tính tổng các khoản trong tệp"}]
    )
    assert [step["tool"] for step in result.steps] == ["file.grep", "calc"]
    assert [step["state"] for step in result.steps] == ["completed", "completed"]
    assert catalogs[1] == ["calc", "file.read_range"]
    assert catalogs[2] == []
    assert tools.calls == ["calc"]


# --- ADR-210: the SKILL.md catalog and the transform tools beyond the cap ----------------------


def p5_view(*names):
    """A trimmed skill view over in-memory owner entries (no filesystem, no live roots)."""
    from src.application.ports.skill_source import SkillEntry
    from src.infrastructure.skill_library import skill_view

    entries = [
        SkillEntry(
            scope="user",
            name=name,
            description=f"Mô tả {name}",
            tier="owner",
            state="ok",
            root_kind="config",
            bytes=10,
            raw_sha256=name,
            has_files=False,
            ignored_keys=(),
        )
        for name in names
    ]
    return skill_view(entries, source=SimpleNamespace())


def test_skill_view_takes_the_legacy_skill_load_place():
    """A SKILL.md view offers skill.load where the legacy selection did, with an enum."""
    registry = full_registry(
        ReadyTools(CREATE_TOOLS.values()),
        memory_requested=True,
        skill_view=p5_view("minutes", "formal-email"),
    )
    catalog = registry.catalog()
    assert names(catalog) == READ_TOOLS + list(EXTRA_ITEMS) + MEASURED_CREATE
    (skill,) = [item for item in catalog if item["name"] == "skill.load"]
    assert skill["args"]["properties"] == {
        "name": {"enum": ["formal-email", "minutes"]}
    }


def test_an_empty_or_sourceless_view_offers_nothing():
    from src.application.ports.skill_source import EMPTY_SKILL_VIEW

    base = names(full_registry(ReadyTools()).catalog())
    sourceless = p5_view("minutes")
    sourceless = type(sourceless)(
        catalog=sourceless.catalog,
        names=sourceless.names,
        entries=sourceless.entries,
        source=None,
    )
    for view in (EMPTY_SKILL_VIEW, sourceless, None, "not a view"):
        assert names(full_registry(ReadyTools(), skill_view=view).catalog()) == base


def test_extras_then_the_promoted_transform_then_creation():
    """Order: measured reads, extras, the promoted transform tool, then creation tools."""
    from src.application.services.transform_intent import (
        TransformTools,
        transform_intent,
    )

    source = {"id": str(uuid4()), "name": "bao cao.docx", "suffix": "docx"}
    text = "sửa lỗi chính tả trong file đính kèm"
    registry = full_registry(
        ReadyTools(CREATE_TOOLS.values()),
        memory_requested=True,
        skill_view=p5_view("minutes"),
        transform_tools=TransformTools(convert=True, edit=True),
        transform_sources=[source],
        transform_intent=transform_intent(text, [source]),
    )
    offered = names(registry.catalog())
    assert offered[: len(READ_TOOLS)] == READ_TOOLS
    assert offered[len(READ_TOOLS) :][:3] == [*EXTRA_ITEMS, "doc.edit_docx"]
    # The edit claims the docx kind; the next creation tool in order takes its place.
    assert "doc.create_docx" not in offered
    assert (
        offered[len(READ_TOOLS) + 3 :]
        == [name for name in CREATE_TOOLS if name != "doc.create_docx"][:5]
    )
