"""Step-0 router: closed enum, strict parse, OR-only widening, fallback and metering (ADR-210 §10)."""

import asyncio
import json
import logging
from itertools import combinations
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from apps.harness import inference as inference_module
from apps.harness import routes
from src.application.ports.skill_source import SkillCatalogRow, SkillEntry, SkillView
from src.application.services import capability_router as router
from src.application.services.capability_router import (
    DELIBERATE_PRESET,
    NO_ROUTE,
    Route,
    RouterInvalid,
    answer_preset,
    audit_fields,
    outcome_of,
    parse_route,
    route_groups,
    router_schema,
    widen,
)
from src.application.services.code_intent import CodeInput
from src.application.services.tool_registry import (
    CREATE_TOOLS,
    MAX_CREATE_ITEMS,
    CreationFlags,
    ToolRegistry,
)
from tests.test_agent_create_tools import ReadyTools, full_registry

ALL_KINDS = router.document_kinds(CREATE_TOOLS)
FLAGS = (
    "ASSISTANT_AGENT_ROUTER",
    "ASSISTANT_SKILL_CATALOG",
    "ASSISTANT_AGENT_TRANSFORM_TOOLS",
    "ASSISTANT_AGENT_CREATE_TOOLS",
    "ASSISTANT_AGENT_IMAGE_TOOL",
)


@pytest.fixture(autouse=True)
def flags_off(monkeypatch):
    for name in FLAGS:
        monkeypatch.delenv(name, raising=False)


def entry(name, scope="user"):
    return SkillEntry(
        scope=scope,
        name=name,
        description="d",
        tier="owner" if scope == "user" else "third_party",
        state="ok",
        root_kind="config" if scope == "user" else "workspace_aevra",
        bytes=10,
        raw_sha256="0" * 64,
        has_files=False,
        ignored_keys=(),
    )


# --- enum construction ---------------------------------------------------------------------------


def test_document_kinds_come_from_the_create_tools_mapping():
    """Pictures have their own group; songs are never offered by the router (ADR-234)."""
    others = ("image", "music")
    assert ALL_KINDS == tuple(c for c in CREATE_TOOLS.values() if c not in others)
    assert not set(others) & set(ALL_KINDS)
    assert len(ALL_KINDS) == len(CREATE_TOOLS) - 2


def test_enum_always_has_none_and_only_offerable_groups():
    assert route_groups() == ("none",)
    groups = route_groups(
        image=True,
        documents=("docx", "pdf", "docx", ""),
        compute=True,
        memory=True,
        convert=True,
        edit_docx=True,
        skills=("a", "", "a", "b"),
    )
    assert groups == (
        "none",
        "image",
        "document:docx",
        "document:pdf",
        "compute",
        "memory",
        "convert",
        "edit_docx",
        "skill:a",
        "skill:b",
    )
    # web and file are never routable: their tools are already measured reads.
    assert not any(g in {"web", "file"} or g.startswith("web") for g in groups)


def test_skill_groups_are_capped():
    names = [f"s{n:02d}" for n in range(40)]
    groups = route_groups(skills=names)
    assert len(groups) == 1 + router.MAX_SKILL_ROUTES
    assert groups[-1] == f"skill:s{router.MAX_SKILL_ROUTES - 1:02d}"


def test_schema_is_the_closed_enum_and_a_boolean():
    schema = router_schema(("none", "image"))
    assert schema == {
        "type": "object",
        "additionalProperties": False,
        "required": ["group", "deliberate"],
        "properties": {
            "group": {"enum": ["none", "image"]},
            "deliberate": {"type": "boolean"},
        },
    }


class Tools:
    def __init__(self, ready=()):
        self.ready = set(ready)

    def creation_ready(self, name):
        return name in self.ready


def fake_request(runner=None):
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(code_runner=runner)),
        state=SimpleNamespace(),
    )


@pytest.mark.parametrize(
    "env, ready, runner, memory, sources, view, expected",
    [
        ({}, set(CREATE_TOOLS.values()), None, None, (), None, ("none",)),
        (
            {"ASSISTANT_AGENT_CREATE_TOOLS": "1"},
            {"docx", "pdf", "image"},
            None,
            None,
            (),
            None,
            ("none", "document:docx", "document:pdf"),
        ),
        (
            {"ASSISTANT_AGENT_CREATE_TOOLS": "1", "ASSISTANT_AGENT_IMAGE_TOOL": "1"},
            {"image", "xlsx"},
            SimpleNamespace(ready=True),
            object(),
            (),
            None,
            ("none", "image", "document:xlsx", "compute", "memory"),
        ),
        # A runner that is not ready, no memory store.
        ({}, set(), SimpleNamespace(ready=False), None, (), None, ("none",)),
        # Transform groups need the flag and a source; edit needs a docx source.
        (
            {},
            set(),
            None,
            None,
            ({"id": "1", "name": "a.docx", "suffix": "docx"},),
            None,
            ("none",),
        ),
        (
            {"ASSISTANT_AGENT_TRANSFORM_TOOLS": "1"},
            set(),
            None,
            None,
            (),
            None,
            ("none",),
        ),
        (
            {"ASSISTANT_AGENT_TRANSFORM_TOOLS": "1"},
            set(),
            None,
            None,
            ({"id": "1", "name": "a.md", "suffix": "md"},),
            None,
            ("none", "convert"),
        ),
        (
            {"ASSISTANT_AGENT_TRANSFORM_TOOLS": "1"},
            set(),
            None,
            None,
            ({"id": "1", "name": "a.docx", "suffix": "docx"},),
            None,
            ("none", "convert", "edit_docx"),
        ),
        # Skill groups only with the catalog flag.
        (
            {},
            set(),
            None,
            None,
            (),
            SkillView(names=("a",), entries=(entry("a"),)),
            ("none",),
        ),
        (
            {"ASSISTANT_SKILL_CATALOG": "1"},
            set(),
            None,
            None,
            (),
            SkillView(names=("a", "b"), entries=(entry("a"), entry("b"))),
            ("none", "skill:a", "skill:b"),
        ),
    ],
)
def test_turn_enum_follows_readiness_and_flags(
    monkeypatch, env, ready, runner, memory, sources, view, expected
):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    service = SimpleNamespace(chat_tools=Tools(ready))
    groups = routes.router_groups(
        service,
        fake_request(runner),
        memory_store=memory,
        skill_view=view,
        transform_sources=sources,
    )
    assert groups == expected


# --- parse ---------------------------------------------------------------------------------------

GROUPS = ("none", "image", "document:pdf", "skill:a")


def test_parse_accepts_exactly_the_schema():
    assert parse_route('{"group":"image","deliberate":false}', GROUPS) == Route(
        "image", False
    )
    assert parse_route(b'{"group":"none","deliberate":true}', GROUPS) == Route(
        "none", True
    )
    assert parse_route('{"deliberate":false,"group":"skill:a"}', GROUPS).skill_name == (
        "a"
    )


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "not json",
        "[]",
        '{"group":"image"}',
        '{"group":"image","deliberate":"yes"}',
        '{"group":"image","deliberate":1}',
        '{"group":"web","deliberate":false}',
        '{"group":"document:docx","deliberate":false}',
        '{"group":"image","deliberate":false,"extra":1}',
        '{"group":null,"deliberate":false}',
        '{"group":"image","deliberate":false}' + " " * 600,
        b"\xff\xfe",
    ],
)
def test_parse_refuses_anything_else(raw):
    with pytest.raises(RouterInvalid):
        parse_route(raw, GROUPS)


class Response:
    def __init__(self, status):
        self.status_code = status


@pytest.mark.parametrize(
    "error, outcome",
    [
        (None, "ok"),
        (TimeoutError(), "timeout"),
        (RouterInvalid(), "invalid"),
        (
            inference_module.IncompleteCompletion("INCOMPLETE", "{", capped=True),
            "invalid",
        ),
        (SimpleNamespace(code="inference_busy"), "busy"),
        (
            httpx.HTTPStatusError(
                "busy",
                request=httpx.Request("POST", "http://x"),
                response=httpx.Response(503),
            ),
            "busy",
        ),
        (
            httpx.HTTPStatusError(
                "x",
                request=httpx.Request("POST", "http://x"),
                response=httpx.Response(500),
            ),
            "error",
        ),
        (RuntimeError("boom"), "error"),
        (httpx.ConnectError("down"), "error"),
    ],
)
def test_failures_are_finite_outcomes(error, outcome):
    assert outcome_of(error) == outcome
    assert outcome in router.ROUTER_OUTCOMES


# --- OR-only mapping (S13) -----------------------------------------------------------------------


def test_widen_table():
    def w(group, **kw):
        return widen(Route(group), create_tools=CREATE_TOOLS, **kw)

    assert widen(None, create_tools=CREATE_TOOLS).empty
    assert w("none").empty
    assert w("image").empty  # image tool not allowed by CreationFlags
    assert w("image", image_allowed=True).requested == {"image.generate"}
    for name, command in CREATE_TOOLS.items():
        if command == "music":
            assert w("document:music").empty
        elif command != "image":
            assert w(f"document:{command}").requested == {name}
    assert w("document:image").empty and w("document:nope").empty
    assert w("compute").code is True
    assert w("compute", arithmetic=True).empty  # ADR-215 calc path kept
    assert w("memory").memory is True
    assert w("convert").transform == "convert"
    assert w("edit_docx").transform == "edit"
    assert w("skill:a").skill == "a"
    assert w("unknown").empty


def names(registry):
    return [item["name"] for item in registry.catalog()]


def subsequence(small, large):
    it = iter(large)
    return all(name in it for name in small)


ROUTES = [
    None,
    NO_ROUTE,
    Route("image"),
    Route("compute"),
    Route("memory"),
    Route("convert"),
    Route("edit_docx"),
    Route("skill:a"),
    Route("none", True),
    *(Route(f"document:{kind}") for kind in ALL_KINDS),
]
REQUESTS = [
    None,
    frozenset(),
    frozenset({"doc.create_docx"}),
    frozenset({"image.generate", "file.create_md"}),
    frozenset(list(CREATE_TOOLS)[1:6]),
]


@pytest.mark.parametrize("route", ROUTES, ids=lambda r: getattr(r, "group", "None"))
@pytest.mark.parametrize("requested", REQUESTS, ids=lambda r: str(len(r or "x")))
@pytest.mark.parametrize("image", [False, True])
@pytest.mark.parametrize("code, memory", [(False, False), (True, True)])
def test_a_route_never_removes_or_reorders(route, requested, image, code, memory):
    tools = ReadyTools(CREATE_TOOLS.values())
    creation = CreationFlags(documents=True, image=image, requested=requested)
    runner = SimpleNamespace(ready=True)

    def build(route):
        return full_registry(
            tools,
            creation=creation,
            code_runner=runner,
            code_requested=code,
            memory_requested=memory,
            route=route,
        )

    before, after = build(None), build(route)
    old, new = names(before), names(after)
    assert set(old) <= set(new)
    assert subsequence([n for n in old if n != "time.now"], new)
    assert after.code_requested >= before.code_requested
    assert after.memory_requested >= before.memory_requested
    req_before = before.creation.requested
    req_after = after.creation.requested
    if req_before is None:
        assert req_after is None
    else:
        assert req_before <= req_after
    # One group adds at most one capability.
    assert len(set(new) - set(old)) <= 1 + ("time.now" in new)


def test_routes_that_add_something_change_the_catalog():
    tools = ReadyTools(CREATE_TOOLS.values())
    creation = CreationFlags(documents=True, image=True, requested=frozenset())
    base = full_registry(tools, creation=creation)
    assert "deck.create_pptx" in names(
        full_registry(tools, creation=creation, route=Route("document:pptx"))
    )
    assert "image.generate" in names(
        full_registry(tools, creation=creation, route=Route("image"))
    )
    coded = full_registry(
        tools,
        creation=creation,
        code_runner=SimpleNamespace(ready=True),
        route=Route("compute"),
    )
    assert "code.run" in names(coded) and "code.run" not in names(base)
    remembered = full_registry(tools, creation=creation, route=Route("memory"))
    assert "memory.remember" in names(remembered)
    # A skill route adds nothing to the registry itself (the caller selects the skill).
    assert names(full_registry(tools, creation=creation, route=Route("skill:a"))) == (
        names(base)
    )


def test_compute_route_keeps_the_calc_path_for_a_bare_expression():
    tools = ReadyTools()
    registry = full_registry(
        tools,
        code_runner=SimpleNamespace(ready=True),
        calc_expression="12*7",
        route=Route("compute"),
    )
    assert registry.code_requested is False and "code.run" not in names(registry)


def test_image_route_needs_the_image_flag():
    tools = ReadyTools(CREATE_TOOLS.values())
    creation = CreationFlags(documents=True, image=False, requested=frozenset())
    registry = full_registry(tools, creation=creation, route=Route("image"))
    assert registry.creation.requested == frozenset()
    assert "image.generate" not in names(registry)


def test_a_route_never_pushes_a_requested_kind_past_the_cap():
    tools = ReadyTools(CREATE_TOOLS.values())
    last = frozenset(list(CREATE_TOOLS)[-MAX_CREATE_ITEMS:])
    creation = CreationFlags(documents=True, image=True, requested=last)
    first_kind = CREATE_TOOLS[next(iter(CREATE_TOOLS))]
    registry = full_registry(
        tools, creation=creation, route=Route(f"document:{first_kind}")
    )
    assert registry.creation.requested == last
    assert names(registry) == names(full_registry(tools, creation=creation))


def test_routed_memory_keeps_the_fact_rules():
    registry = full_registry(
        ReadyTools(), memory_fact="Tôi thích cà phê đen", route=Route("memory")
    )
    assert registry.memory_requested is True
    assert registry.memory_fact is not None


def test_transform_route_needs_a_source():
    registry = full_registry(ReadyTools(), route=Route("convert"))
    assert registry.transform_intent is None
    explicit = object()
    kept = full_registry(
        ReadyTools(),
        route=Route("convert"),
        transform_intent=explicit,
        transform_sources=({"id": "1", "name": "a.md", "suffix": "md"},),
    )
    # A regex intent is never replaced by the routed one.
    assert kept.transform_intent is explicit


def test_routed_transform_intent_shape():
    md = ({"id": "1", "name": "a.md", "suffix": "md"},)
    docx = ({"id": "2", "name": "a.docx", "suffix": "docx"},)
    intent = router.routed_transform_intent("convert", md)
    assert intent.kind == "convert" and {"pdf", "docx"} <= intent.targets
    assert not intent.claims_create_kinds
    assert router.routed_transform_intent("edit", md) is None
    assert router.routed_transform_intent("edit", docx).targets == {"docx"}
    assert router.routed_transform_intent("convert", ()) is None


def test_routed_transform_intent_reaches_the_registry():
    md = ({"id": "1", "name": "a.md", "suffix": "md"},)
    registry = full_registry(ReadyTools(), route=Route("convert"), transform_sources=md)
    assert registry.transform_intent.kind == "convert"
    assert not registry.transform_intent.claims_create_kinds


def test_route_inputs_are_inert_with_code_inputs():
    # code.run with inputs keeps its argument schema whether it came from regex or a route.
    inputs = (CodeInput("inline-1", "a.csv", 8, content=b"a,b\n1,2\n"),)
    regex = full_registry(
        ReadyTools(),
        code_runner=SimpleNamespace(ready=True),
        code_requested=True,
        code_inputs=inputs,
    )
    routed = full_registry(
        ReadyTools(),
        code_runner=SimpleNamespace(ready=True),
        code_inputs=inputs,
        route=Route("compute"),
    )
    assert json.dumps(regex.catalog()) == json.dumps(routed.catalog())


# --- deliberate preset ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "preset, deliberate, expected",
    [
        ("fast", True, DELIBERATE_PRESET),
        ("balanced", True, DELIBERATE_PRESET),
        ("auto", True, DELIBERATE_PRESET),
        ("deep", True, "deep"),
        ("unlimited", True, "unlimited"),
        ("fast", False, "fast"),
        ("balanced", False, "balanced"),
    ],
)
def test_deliberate_raises_only_the_answer_preset(preset, deliberate, expected):
    assert answer_preset(preset, Route("none", deliberate)) == expected
    assert answer_preset(preset, None) == preset


def test_with_route_applies_preset_and_routed_skill_to_the_answer_only():
    request = SimpleNamespace(state=SimpleNamespace())
    options = {"preset": "fast", "evidence": ()}
    assert routes.with_route(options, request) is options
    request.state.agent_route = Route("image", True)
    assert routes.with_route(options, request)["preset"] == "deep"
    assert options["preset"] == "fast"
    doc = object()
    request.state.agent_routed_skill = doc
    assert routes.with_route(options, request)["skill"] is doc
    selected = {"preset": "balanced", "skill": "explicit"}
    assert routes.with_route(selected, request)["skill"] == "explicit"


# --- turn_route: fallback, timeout, metering, audit ------------------------------------------------


class RouterInference:
    def __init__(self, result=None, *, delay=0.0, error=None):
        self.result, self.delay, self.error = result, delay, error
        self.calls = []

    async def route(
        self, messages, *, groups, skill_rows=(), attachments=None, **options
    ):
        self.calls.append(
            dict(
                messages=messages, groups=groups, skill_rows=skill_rows, options=options
            )
        )
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.result


def turn(inference, *, options=None, latest="vẽ một con rồng", view=None, request=None):
    service = SimpleNamespace(chat_tools=Tools(), inference=inference)
    body = SimpleNamespace(attachments=[], workspace_id=None)
    request = request or fake_request()
    messages = [{"role": "user", "content": latest}]
    route = asyncio.run(
        routes.turn_route(
            service,
            request,
            uuid4(),
            body,
            messages,
            latest,
            options or {},
            skill_view=view,
        )
    )
    return route, request


def test_router_off_never_calls_core():
    inference = RouterInference((Route("image"), {}))
    route, _ = turn(inference)
    assert route is None and inference.calls == []


def test_empty_message_never_routes(monkeypatch):
    monkeypatch.setenv("ASSISTANT_AGENT_ROUTER", "1")
    inference = RouterInference((Route("image"), {}))
    assert turn(inference, latest="   ")[0] is None and inference.calls == []


def test_router_on_returns_the_route_and_meters_it_separately(monkeypatch, caplog):
    monkeypatch.setenv("ASSISTANT_AGENT_ROUTER", "1")
    meter = {}
    timings = {"prompt_n": 210, "cache_n": 4000, "prompt_ms": 40.0, "predicted_n": 9}
    inference = RouterInference((Route("none", True), timings))
    with caplog.at_level(logging.INFO, logger=routes.LOGGER.name):
        route, request = turn(inference, options={"usage_meter": meter, "memory": "m"})
    assert route == Route("none", True)
    assert request.state.agent_route == route
    assert "decision" not in meter
    assert meter["router"]["prompt_n"] == 210 and meter["router"]["cache_n"] == 4000
    assert meter["router"]["completion_n"] == 9 and meter["router"]["seconds"] >= 0
    assert inference.calls[0]["groups"] == ("none",)
    assert inference.calls[0]["options"]["memory"] == "m"
    line = next(
        r.getMessage() for r in caplog.records if "agent_router" in r.getMessage()
    )
    assert "outcome=ok" in line and "group=none" in line and "deliberate=True" in line


@pytest.mark.parametrize(
    "error, outcome",
    [
        (RouterInvalid(), "invalid"),
        (SimpleNamespace(), None),
        (RuntimeError("x"), "error"),
        (inference_module.IncompleteCompletion("INCOMPLETE", None), "invalid"),
    ],
)
def test_router_errors_give_no_route(monkeypatch, caplog, error, outcome):
    monkeypatch.setenv("ASSISTANT_AGENT_ROUTER", "1")
    if outcome is None:
        error, outcome = RuntimeError("x"), "error"
    meter = {}
    inference = RouterInference(error=error)
    with caplog.at_level(logging.INFO, logger=routes.LOGGER.name):
        route, request = turn(inference, options={"usage_meter": meter})
    assert route is None and request.state.agent_route is None
    assert f"outcome={outcome}" in caplog.text
    assert meter["router"]["prompt_n"] == -1


def test_router_timeout_falls_back(monkeypatch, caplog):
    monkeypatch.setenv("ASSISTANT_AGENT_ROUTER", "1")
    monkeypatch.setattr(router, "ROUTER_SECONDS", 0.05)
    inference = RouterInference((Route("image"), {}), delay=5)
    with caplog.at_level(logging.INFO, logger=routes.LOGGER.name):
        route, _ = turn(inference)
    assert route is None and "outcome=timeout" in caplog.text


def test_router_cancellation_propagates(monkeypatch):
    monkeypatch.setenv("ASSISTANT_AGENT_ROUTER", "1")
    inference = RouterInference((Route("image"), {}), delay=5)
    service = SimpleNamespace(chat_tools=Tools(), inference=inference)
    body = SimpleNamespace(attachments=[], workspace_id=None)

    async def main():
        task = asyncio.create_task(
            routes.turn_route(
                service,
                fake_request(),
                uuid4(),
                body,
                [{"role": "user", "content": "x"}],
                "x",
                {},
            )
        )
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())


def test_skill_route_resolves_through_the_library(monkeypatch):
    monkeypatch.setenv("ASSISTANT_AGENT_ROUTER", "1")
    monkeypatch.setenv("ASSISTANT_SKILL_CATALOG", "1")
    view = SkillView(
        catalog=(SkillCatalogRow("a", "d"),),
        names=("a",),
        entries=(entry("a", "workspace"),),
    )
    doc = object()
    resolved = []

    def resolve_skill(owner, workspace_id, scope, name):
        resolved.append((scope, name))
        return doc

    inference = RouterInference((Route("skill:a"), {}))
    service = SimpleNamespace(
        chat_tools=Tools(), inference=inference, resolve_skill=resolve_skill
    )
    request = fake_request()
    route = asyncio.run(
        routes.turn_route(
            service,
            request,
            uuid4(),
            SimpleNamespace(attachments=[], workspace_id=None),
            [{"role": "user", "content": "dùng skill a"}],
            "dùng skill a",
            {},
            skill_view=view,
        )
    )
    assert route.skill_name == "a" and resolved == [("workspace", "a")]
    assert request.state.agent_routed_skill is doc
    assert inference.calls[0]["groups"] == ("none", "skill:a")
    assert inference.calls[0]["skill_rows"] == view.catalog


def test_a_selected_skill_is_never_replaced_by_a_route(monkeypatch):
    monkeypatch.setenv("ASSISTANT_AGENT_ROUTER", "1")
    view = SkillView(names=("a",), entries=(entry("a"),))
    inference = RouterInference((Route("skill:a"), {}))
    route, request = turn(inference, options={"skill": "explicit"}, view=view)
    assert route.skill_name == "a"
    assert getattr(request.state, "agent_routed_skill", None) is None


def test_agent_seconds_adds_the_router_bound_only_when_on(monkeypatch):
    service = SimpleNamespace(chat_tools=None)
    off = routes.agent_seconds(service)
    monkeypatch.setenv("ASSISTANT_AGENT_ROUTER", "1")
    assert routes.agent_seconds(service) == off + router.ROUTER_SECONDS


def test_usage_frame_gains_the_router_row_only_when_metered():
    frame = routes.chat_tools.sse({"usage": {"input_tokens": 5}}, event="context")
    assert routes.with_usage_router(frame, None) == frame
    changed = routes.with_usage_router(frame, {"prompt_n": 1})
    payload = json.loads(changed[len(routes.CONTEXT_FRAME) :].strip())
    assert payload["usage"] == {"input_tokens": 5, "router": {"prompt_n": 1}}
    assert routes.with_usage_router(b"data: x\n\n", {"prompt_n": 1}) == b"data: x\n\n"


# --- ProductInference.route ------------------------------------------------------------------------


def test_route_goes_through_plan_with_the_grammar_and_token_cap():
    seen = {}

    class Recording(inference_module.ProductInference):
        async def plan(self, messages, **options):
            seen.update(messages=messages, **options)
            return '{"group":"image","deliberate":false}', {
                "plan_timings": {"prompt_n": 1, "cache_n": 2}
            }

    groups = ("none", "image")
    messages = [{"role": "user", "content": "minh họa cảnh hoàng hôn"}]
    route, timings = asyncio.run(
        Recording().route(
            messages,
            groups=groups,
            attachments=[b"a"],
            memory="mem",
            instructions="ins",
            preset="balanced",
            unrelated=1,
        )
    )
    assert route == Route("image") and timings == {"prompt_n": 1, "cache_n": 2}
    assert seen["schema"] == router_schema(groups)
    assert seen["max_output_tokens"] == inference_module.ROUTER_TOKENS == 32
    assert seen["evidence"] == [b"a"]
    assert seen["memory"] == "mem" and seen["instructions"] == "ins"
    assert "preset" not in seen and "unrelated" not in seen and "tools" not in seen
    assert seen["messages"] == inference_module.router_request(messages, groups)


def test_route_refuses_an_answer_outside_the_enum():
    class Recording(inference_module.ProductInference):
        async def plan(self, messages, **options):
            return '{"group":"document:pdf","deliberate":false}', {}

    with pytest.raises(RouterInvalid):
        asyncio.run(
            Recording().route([{"role": "user", "content": "x"}], groups=("none",))
        )


def test_audit_fields_are_closed():
    fields = audit_fields(Route("image", True), "ok", ms=12, prompt_n=3, cache_n=4)
    assert fields == {
        "group": "image",
        "skill": None,
        "deliberate": True,
        "outcome": "ok",
        "ms": 12,
        "prompt_n": 3,
        "cache_n": 4,
    }
    assert audit_fields(None, "weird", ms=0)["outcome"] == "error"


def test_every_pair_of_groups_stays_one_group_per_turn():
    # A route names exactly one group: no combination of two groups parses.
    groups = route_groups(image=True, documents=ALL_KINDS, compute=True, memory=True)
    for first, second in combinations(groups, 2):
        with pytest.raises(RouterInvalid):
            parse_route(
                json.dumps({"group": [first, second], "deliberate": False}), groups
            )


def test_registry_without_route_is_the_default():
    registry = ToolRegistry(ReadyTools(), uuid4())
    assert registry.route is None
