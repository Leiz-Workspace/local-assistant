"""Context usage and compaction routes, stream context frame and decision context (ADR-208 §4.4-4.5)."""

import ast
import asyncio
import json
import logging
import re
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.core.model_config import get_model_profile
from apps.api.services.llama_gateway import GatewayError
from apps.harness import context_catalog, context_routes, routes
from apps.harness.main import compose
from apps.harness.service import AdmissionPreempted
from src.application.services import compact_summary as cs
from tests.plain_inference import PlainProductInference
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
    return PlainProductInference(transport=httpx.MockTransport(backend)), backend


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


def test_a_probe_marks_the_stand_in_message_of_a_new_chat(auth_settings, tmp_path):
    inference, _ = product()
    with client_for(tmp_path, inference) as client:
        body = {"messages": [{"role": "user", "content": "…"}], "preset": "deep"}
        plain, probe = (
            client.post(USAGE, headers=bearer(auth_settings), json={**body, **extra})
            for extra in ({}, {"probe": True})
        )
    assert plain.json()["probe"] is False and probe.json()["probe"] is True
    assert plain.json()["input_tokens"] == probe.json()["input_tokens"] > 0
    # The names are listed only for the caller that asks for them.
    assert "catalog" not in plain.json() and "catalog" not in probe.json()


def catalog_of(client, auth_settings, **extra):
    response = client.post(
        USAGE,
        headers=bearer(auth_settings),
        json={"messages": [CURRENT], "catalog": True, **extra},
    )
    assert response.status_code == 200 and response.json()["exact"] is True
    return response.json()["catalog"]


def with_tools(client):
    """The agent loop is on, which the plain test inference leaves out."""
    client.app.state.product_harness.inference.agent_call = lambda *_: None


def mcp_registry(owner):
    binding = SimpleNamespace(
        name="mcp__git__status",
        description="Trạng thái bí mật của kho",
        schema={"type": "object", "properties": {}},
        input_schema={"type": "object", "properties": {}},
    )
    return SimpleNamespace(
        adapter=SimpleNamespace(owner=owner), bindings={binding.name: binding}
    )


def test_the_catalog_lists_tools_by_name_and_counts_them_once(
    auth_settings, tmp_path, monkeypatch
):
    plain = context_catalog.aevra_tools
    # The test app can create no file, so a tool of that kind is added here.
    extra = {"name": "doc.create_docx", "description": "Tạo tệp Word", "args": {}}
    monkeypatch.setattr(
        context_catalog, "aevra_tools", lambda *args: [*plain(*args), extra]
    )
    inference, _ = product()
    counted = []
    real = inference.count_texts

    async def count_texts(texts):
        counted.append(len(texts))
        return await real(texts)

    inference.count_texts = count_texts
    with client_for(tmp_path, inference) as client:
        with_tools(client)
        first = catalog_of(client, auth_settings)
        second = catalog_of(client, auth_settings)
    tools = first["tools"]["aevra"]
    assert tools["count"] == len(tools["names"]) == len(set(tools["names"]))
    assert "calc" in tools["names"] and tools["tokens"] > 0
    assert set(first["tools"]) == {"aevra"}
    # The same definitions are not counted again.
    assert second == first and counted == [2]
    assert set(tools) == {"count", "tokens", "names", "always"}
    # The others are sent only by a question that needs them.
    always = tools["always"]
    assert always["count"] == tools["count"] - 1
    assert 0 < always["tokens"] < tools["tokens"]


def test_the_frame_of_the_tools_is_the_one_of_the_chat_template():
    folder = Path(context_catalog.__file__).parents[2] / "configs/chat_templates"
    for name in ("core-non-thinking", "unrestricted-non-thinking"):
        template = (folder / f"{name}.jinja").read_text()
        block = template.split("{%- if tools and", 1)[1].split("{%- if messages[0]")[0]
        # The string literals of the block; the line break before each tool is one of them.
        pieces = re.findall(r"""\{\{- ("[^"]*"|'[^']*') \}\}""", block)
        text = "".join(ast.literal_eval(piece) for piece in pieces)
        assert text == "<|im_start|>system\n" + "".join(context_catalog.TOOL_FRAME)


def test_the_tools_of_every_question_are_those_of_a_plain_turn(auth_settings, tmp_path):
    inference, _ = product()
    with client_for(tmp_path, inference) as client:
        with_tools(client)
        request = SimpleNamespace(app=client.app)
        service = client.app.state.product_harness
        names = {
            item["name"]
            for item in context_catalog.always_tools(request, "owner", service, None)
        }
        listed = catalog_of(client, auth_settings)["tools"]["aevra"]["names"]
    assert {"calc", "time.now"} <= names <= set(listed)
    assert not {"code.run", "doc.create_docx", "file.edit_plan"} & names


def test_the_catalog_has_no_tools_while_the_agent_loop_is_off(auth_settings, tmp_path):
    inference, _ = product()
    with client_for(tmp_path, inference) as client:
        assert catalog_of(client, auth_settings)["tools"] == {}


def test_the_catalog_survives_a_tokenizer_that_fails(auth_settings, tmp_path):
    inference, _ = product()

    async def count_texts(texts):
        raise RuntimeError("no tokenizer")

    inference.count_texts = count_texts
    with client_for(tmp_path, inference) as client:
        with_tools(client)
        tools = catalog_of(client, auth_settings)["tools"]["aevra"]
    assert tools["tokens"] is None and tools["count"] > 0
    assert tools["always"]["tokens"] is None and tools["always"]["count"] > 0


def test_a_catalog_that_fails_never_loses_the_measurement(
    auth_settings, tmp_path, monkeypatch
):
    async def broken(*args):
        raise RuntimeError("no catalog")

    monkeypatch.setattr(context_routes, "context_catalog", broken)
    inference, _ = product()
    with client_for(tmp_path, inference) as client:
        response = client.post(
            USAGE,
            headers=bearer(auth_settings),
            json={"messages": [CURRENT], "catalog": True},
        )
    assert response.status_code == 200 and response.json()["exact"] is True
    assert "catalog" not in response.json()


def test_a_part_that_cannot_be_read_is_left_out(auth_settings, tmp_path, monkeypatch):
    def broken(*args):
        raise RuntimeError("no skills")

    monkeypatch.setattr(context_catalog, "skill_names", broken)
    inference, _ = product()
    with client_for(tmp_path, inference) as client:
        catalog = catalog_of(client, auth_settings)
    assert "skills" not in catalog and "files" in catalog


def test_mcp_and_google_tools_are_listed_for_their_owner_only(monkeypatch):
    """Both belong to one configured owner; another owner sees no name of them."""
    tools = SimpleNamespace()
    manifest = SimpleNamespace(
        owner_id="owner",
        tools=[
            SimpleNamespace(name="gmail.search", description="", effect="R"),
            SimpleNamespace(name="gmail.send", description="", effect="W"),
        ],
    )
    service = SimpleNamespace(
        chat_tools=tools,
        mcp_registry=mcp_registry("owner"),
        connector_runtime=SimpleNamespace(available=lambda: True, manifest=manifest),
    )
    for method in ("_mcp_schema", "_connector_schema"):
        monkeypatch.setattr(context_catalog.ToolRegistry, method, lambda self, item: {})
    ready = []
    monkeypatch.setattr(
        context_catalog, "connector_actions_ready", lambda *_: bool(ready)
    )

    def listed(read, owner):
        return [item["name"] for item in read(None, owner, service, None)]

    assert listed(context_catalog.mcp_tools, "owner") == ["mcp__git__status"]
    assert listed(context_catalog.google_tools, "owner") == ["gmail.search"]
    ready.append(True)
    assert listed(context_catalog.google_tools, "owner") == [
        "gmail.search",
        "gmail.send",
    ]
    assert listed(context_catalog.mcp_tools, "other") == []
    assert listed(context_catalog.google_tools, "other") == []
    service.connector_runtime.available = lambda: False
    assert listed(context_catalog.google_tools, "owner") == []


def test_skills_and_files_are_names_without_their_text():
    entry = partial(SimpleNamespace, scope="user", description="mô tả riêng")
    library = SimpleNamespace(
        entries=lambda owner, workspace: [
            entry(name="viet-email", state="ok"),
            entry(name="hong", state="invalid"),
        ]
    )
    state = SimpleNamespace(
        instructions_store=SimpleNamespace(
            read=lambda owner: SimpleNamespace(state="ok", text="nội dung riêng")
        ),
        memory_store=SimpleNamespace(
            view=lambda owner: SimpleNamespace(entries=["điều riêng", "khác"])
        ),
    )
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    body = SimpleNamespace(workspace_id=None)
    args = (request, "owner", SimpleNamespace(skill_library=library), body)
    assert context_catalog.skill_names(*args) == [
        {"name": "viet-email", "scope": "user"}
    ]
    assert context_catalog.instruction_files(*args) == [
        {"kind": "instructions", "scope": "user"},
        {"kind": "memory", "entries": 2},
    ]


@pytest.mark.asyncio
async def test_a_tokenizer_answer_without_tokens_is_an_error():
    def backend(request):
        return httpx.Response(200, json={"error": "x"})

    inference = PlainProductInference(transport=httpx.MockTransport(backend))
    with pytest.raises(GatewayError):
        await inference.count_texts(["a"])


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
        client.portal.call(partial(admission.acquire, whole=True))
        try:
            response = client.post(
                USAGE, headers=bearer(auth_settings), json={"messages": [CURRENT]}
            )
        finally:
            admission.release(whole=True)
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
    failing = PlainProductInference(transport=httpx.MockTransport(broken))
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
        client.portal.call(partial(admission.acquire, whole=True))
        try:
            response = client.post(
                COMPACT,
                headers=bearer(auth_settings),
                json=compact_body(keep_recent="auto", mode="auto"),
            )
        finally:
            admission.release(whole=True)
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
        assert not client.app.state.product_harness.admission.in_use()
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
        assert not client.app.state.product_harness.admission.in_use()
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
        client.portal.call(partial(admission.acquire, whole=True))
        try:
            response = client.post(
                COMPACT, headers=bearer(auth_settings), json=compact_body()
            )
        finally:
            admission.release(whole=True)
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
        # Other people have the other places.
        for _ in range(admission.places - 1):
            await admission.acquire()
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
        for _ in range(admission.places - 1):
            admission.release()
        assert not admission.in_use()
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


# --- the agent turn -----------------------------------------------------------------------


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
        inference=SimpleNamespace(agent_call=lambda: None),
        chat_tools=object(),
        skills=SimpleNamespace(catalog_for=lambda owner: []),
        profile="core",
        mcp_registry=None,
    )
    options, _ = routes.chat_options(body, "owner", service)
    await routes.run_agent(body, "owner", service, options)
    registry = FakeRegistry.instances[-1]
    assert registry.tainted_by == (["history_summary"] if assistant_note else [])
    assert FakeLoop.seen[-1]["compact"] is body.compact
