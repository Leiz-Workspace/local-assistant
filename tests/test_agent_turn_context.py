"""Agent turns see the turn's attachments, file ids, memory and skill, and answer on the normal path."""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_harness_chat_stream import frames

from apps.harness import routes
from apps.harness.inference import EVIDENCE_SLOTS, IncompleteCompletion
from src.application.services import context_composer
from src.application.services.agent_loop import (
    AgentLoop,
    AgentResult,
    ToolObservation,
    failure_code,
)
from src.infrastructure.skill_library import SkillLibrary
from tests.test_agent_create_tools import agent_client, answer, call, hand_over
from tests.test_product_harness import PREFIX, bearer

FILE_ID = "6f1c2b8e-3d4a-4b5c-9d6e-7f8091a2b3c4"
CATALOG = (
    {"name": "calc", "effect": "R", "description": "calc", "args": {"type": "object"}},
)


class Memory:
    """Owner memory stub (store v2 view); writing is never reached by these tests."""

    def __init__(self, text):
        self.text, self.owners, self.proposals = text, [], []

    def view(self, owner):
        from src.application.services.harness_memory import MemoryView

        self.owners.append(owner)
        entries = ()
        if self.text:
            moment = "2026-12-08T00:00:00Z"
            entries = (
                {
                    "id": "00000000-0000-4000-8000-000000000001",
                    "scope_id": "global",
                    "kind": "fact",
                    "text": self.text,
                    "origin": "owner_edit",
                    "reviewed": False,
                    "created_at": moment,
                    "updated_at": moment,
                    "source": {"conversation_id": None, "turn_id": None},
                    "rev": 1,
                },
            )
        return MemoryView(
            revision=1,
            settings={"use_memory": True, "auto_save": True},
            entries=entries,
            summary={"text": "", "generated_at": None, "revision": 0},
            proposals=(),
            usage={"entries": len(entries), "bytes": len(self.text.encode())},
        )

    def propose(self, owner, ops, **options):
        """Record a proposal the way the store returns it."""
        self.proposals.append((owner, ops, options))
        return {"id": str(uuid4()), "conversation_id": None, "turn_id": None}

    def remember(self, *args, **kwargs):
        raise AssertionError("not called")


def record_actions(inference, actions):
    """Replace the scripted agent step with one that also records its options."""
    seen, queue = [], list(actions)

    async def agent_call(messages, *, tools=(), **options):
        seen.append(dict(options, catalog=[item["function"]["name"] for item in tools]))
        return queue.pop(0)

    inference.agent_call = agent_call
    return seen


async def byte_tokens(messages):
    """A deterministic token counter: four UTF-8 bytes per token."""
    return sum(len(item["content"].encode()) for item in messages) // 4


# --- attachment evidence with file ids ---------------------------------------------------------


def test_agent_attachment_evidence_names_the_kept_file_id():
    """The header names file_id so file.* can open exactly this upload."""
    kept = routes.ChatAttachment(name="hopdong.pdf", content="Điều 1", file_id=FILE_ID)
    plain = routes.ChatAttachment(name="van-ban-dan.txt", content="Doanh thu")
    assert routes.agent_attachment_evidence(kept) == (
        f"Attached file: hopdong.pdf (file_id={FILE_ID})\n\nĐiều 1".encode()
    )
    assert routes.agent_attachment_evidence(plain) == routes.attachment_evidence(plain)
    # Size checks and the final answer keep the historical header.
    assert (
        routes.attachment_evidence(kept)
        == "Attached file: hopdong.pdf\n\nĐiều 1".encode()
    )


def test_agent_attachment_at_the_byte_cap_is_shortened_explicitly():
    """An attachment that fills the cap is shortened with a marker, never dropped by the composer."""
    header = len(b"Attached file: big.txt\n\n")
    content = "ệ" * ((routes.ATTACHMENT_BYTES - header) // 3)
    kept = routes.ChatAttachment(name="big.txt", content=content, file_id=FILE_ID)
    raw = routes.agent_attachment_evidence(kept)
    assert len(raw) <= routes.ATTACHMENT_BYTES
    assert raw.startswith(f"Attached file: big.txt (file_id={FILE_ID})".encode())
    assert raw.endswith(routes.KEPT_TEXT_SHORTENED.encode())
    raw.decode("utf-8")


# --- final answer options ----------------------------------------------------------------------


def observation(tool="calc", state="completed", text="[UNTRUSTED TOOL RESULT]5"):
    return ToolObservation("0", tool, state, None, text)


def test_no_tool_turn_answers_exactly_as_a_plain_turn():
    """A loop that executed no tool leaves the normal answer options untouched."""
    turn = {"preset": "deep", "evidence": [b"Attached file: a.txt\n\nalpha"]}
    assert routes.agent_answer_options(turn, AgentResult("x", [], [], [])) is turn


def test_tool_turn_answer_reads_latest_result_then_attachments_then_older_results():
    """As on /tool: the latest result first and required, then attachments, then older results.

    A rejected repeat is not a result.
    """
    turn = {"preset": "balanced", "evidence": [b"A1", b"A2"]}
    results = [
        observation("web.search", text="s"),
        observation("web.fetch", "failed", "Tool failed."),
        observation("web.fetch", "rejected", "Repeated action rejected"),
        observation("calc", text="5"),
    ]
    steps = [{"index": index} for index in range(3)]
    final = routes.agent_answer_options(turn, AgentResult("x", steps, results, []))
    assert final["preset"] == "balanced"
    assert final["evidence"][0].startswith(b"Tool result: calc (completed):")
    assert final["evidence"][1:3] == [b"A1", b"A2"]
    assert final["evidence"][3].startswith(b"Tool result: web.fetch (failed):")
    assert final["required_evidence"] == (0,)
    assert turn["evidence"] == [b"A1", b"A2"]


@pytest.mark.asyncio
async def test_final_answer_keeps_the_latest_result_when_attachments_fill_the_budget(
    monkeypatch,
):
    """Regression (round 2): attachments first could cost the answer its tool result."""
    monkeypatch.setattr(context_composer, "require_current_binding", lambda: None)
    attachments = [
        ("Attached file: a0.txt\n\n" + "x" * 65000).encode(),
        ("Attached file: a1.txt\n\n" + "y" * 62000).encode(),
    ]
    grep = observation("file.grep", text="Bên B: Nguyễn Văn A " * 50)
    final = routes.agent_answer_options(
        {"evidence": attachments}, AgentResult("", [{"index": 0}], [grep], [])
    )

    async def omitted(evidence):
        _, report = await context_composer.compose_context(
            [{"role": "user", "content": "Bên B tên gì?"}],
            count_tokens=byte_tokens,
            preset="fast",
            evidence=evidence,
        )
        return {entry["index"] for entry in report["omitted_evidence"]}

    # The old attachments-first order fitted both files and dropped the result (index 2).
    assert await omitted([*attachments, final["evidence"][0]]) == {2}
    assert final["required_evidence"] == (0,)
    assert await omitted(final["evidence"]) == {2}
    assert final["evidence"][2] == attachments[1]


@pytest.mark.parametrize("files, results", [(3, 1), (4, 4), (10, 4)])
def test_tool_results_have_places_beside_ten_attachments(files, results):
    """The latest result comes first, every file stays, and nothing is refused (ADR-252)."""
    attached = [f"A{number}".encode() for number in range(files)]
    observed = [observation(text=str(number)) for number in range(6)]
    agent = AgentResult("x", [{"index": 0}], observed, [])
    evidence = routes.agent_answer_options({"evidence": attached}, agent)["evidence"]
    assert evidence[0].endswith(b"5") and evidence[1 : 1 + files] == attached
    assert len(evidence) == files + results < EVIDENCE_SLOTS


# --- through the authenticated routes ----------------------------------------------------------


def chat_body(text, **extra):
    return {"messages": [{"role": "user", "content": text}], **extra}


def route_dir(tmp_path, path):
    """A fresh directory per route, so one test can compose the app twice."""
    folder = tmp_path / path.strip("/").replace("/", "-")
    folder.mkdir()
    return folder


@pytest.mark.usefixtures("files_without_orders")
def test_chat_agent_turn_sees_attachment_file_id_and_memory(
    auth_settings, tmp_path, monkeypatch
):
    """The agent step gets the attachment with its file_id and the owner memory (audit 6/30/49)."""
    client, inference = agent_client(tmp_path, monkeypatch, [])
    seen = record_actions(inference, [hand_over()])
    body = chat_body(
        "Tóm tắt tệp này",
        preset="deep",
        attachments=[
            {"name": "hopdong.pdf", "content": "Điều 1. Bên B", "file_id": FILE_ID},
            {"name": "van-ban-dan.txt", "content": "Doanh thu quý 3 tăng 12%"},
        ],
    )
    with client:
        memory = Memory("Chủ sở hữu tên Lan.")
        client.app.state.memory_store = memory
        response = client.post(
            PREFIX + "/chat", headers=bearer(auth_settings), json=body
        )
    assert response.status_code == 200, response.text
    (options,) = seen
    assert options["attachments"] == [
        f"Attached file: hopdong.pdf (file_id={FILE_ID})\n\nĐiều 1. Bên B".encode(),
        "Attached file: van-ban-dan.txt\n\nDoanh thu quý 3 tăng 12%".encode(),
    ]
    # The memory block is the rendered entry list (ADR-207 §5.3).
    assert options["memory"] == "- (fact) Chủ sở hữu tên Lan."
    # A step without an answer then answers on the normal path with the user's preset.
    reply = response.json()
    assert reply["result"]["choices"][0]["message"]["content"] == (
        # Nobody asked for a file, so the host adds no status line (ADR-222 §15).
        "fixture answer"
    )
    assert reply["agent_steps"] == [] and reply["context"]["agent_steps"] == []
    ((messages, final),) = inference.calls
    assert messages == body["messages"]
    assert final["preset"] == "deep"
    assert final["memory"] == "- (fact) Chủ sở hữu tên Lan."
    assert final["evidence"] == [
        "Attached file: hopdong.pdf\n\nĐiều 1. Bên B".encode(),
        "Attached file: van-ban-dan.txt\n\nDoanh thu quý 3 tăng 12%".encode(),
    ]
    assert "required_evidence" not in final


SKILL_MD = "---\nname: {name}\ndescription: {description}\n---\n{body}"


def write_skills(root, *names):
    """Write owner-only SKILL.md files into a temp user root (never the owner's live roots)."""
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in names:
        folder = root / name
        folder.mkdir(mode=0o700)
        path = folder / "SKILL.md"
        path.write_text(
            SKILL_MD.format(
                name=name, description=f"Mô tả {name}", body=f"Cách làm {name}.\n"
            ),
            encoding="utf-8",
        )
        path.chmod(0o600)
    return root


def test_selected_skill_is_honoured_on_an_agent_turn(
    auth_settings, tmp_path, monkeypatch
):
    """Regression (audit 7): run_agent used to replace the selected skill with None.

    The selected SKILL.md reaches the step and the answer; another installed skill is
    never offered to the model, so the measured 8-entry catalog stays.
    """
    client, inference = agent_client(tmp_path, monkeypatch, [])
    root = write_skills(
        tmp_path / "config" / "aevra" / "skills", "formal-email", "minutes"
    )
    seen = record_actions(inference, [hand_over()])
    with client:
        client.app.state.product_harness.skill_library = SkillLibrary(config_root=root)
        response = client.post(
            PREFIX + "/chat",
            headers=bearer(auth_settings),
            json=chat_body(
                "Đọc nguồn", skill={"scope": "user", "name": "formal-email"}
            ),
        )
    assert response.status_code == 200, response.text
    (options,) = seen
    assert options["skill"].entry.name == "formal-email"
    assert len(options["catalog"]) == 8
    assert not any(name.startswith("skill.") for name in options["catalog"])
    assert "skill_catalog" not in options
    ((_, final),) = inference.calls
    assert final["skill"].entry.name == "formal-email"


def test_stream_no_tool_turn_streams_the_normal_answer_with_the_preset(
    auth_settings, tmp_path, monkeypatch
):
    """/chat/stream: a step without an answer streams the ordinary answer, token frames included."""
    client, inference = agent_client(tmp_path, monkeypatch, [hand_over()])
    with client:
        response = client.post(
            PREFIX + "/chat/stream",
            headers=bearer(auth_settings),
            json=chat_body("Chào", preset="balanced"),
        )
    assert response.status_code == 200
    parsed = frames(response.text)
    assert parsed[-1] == ("message", "[DONE]")
    contents = [
        json.loads(data)["choices"][0]["delta"]["content"]
        for event, data in parsed[:-1]
        if event == "message"
    ]
    # The step's call markup is not shown; the product stream's tokens are.
    assert contents == ["fixture"]
    ((messages, options),) = inference.calls
    assert options["product"] is True and options["preset"] == "balanced"
    assert "evidence" not in options


@pytest.mark.parametrize(
    "path,stream,streamed",
    [
        ("/chat/stream", False, False),
        ("/chat", True, True),
        ("/chat/stream", None, True),
        ("/chat", None, False),
        ("/chat", False, False),
        ("/chat/stream", True, True),
    ],
)
def test_the_stream_field_picks_the_reply_form_on_either_chat_route(
    auth_settings, tmp_path, monkeypatch, path, stream, streamed
):
    """ADR-229: "stream" false gives /chat's JSON and true gives the stream; omitted keeps the route's."""
    client, inference = agent_client(tmp_path, monkeypatch, [hand_over()])
    extra = {} if stream is None else {"stream": stream}
    with client:
        response = client.post(
            PREFIX + path,
            headers=bearer(auth_settings),
            json=chat_body("Chào", preset="balanced", **extra),
        )
    assert response.status_code == 200, response.text
    if streamed:
        assert response.headers["content-type"].startswith("text/event-stream")
        assert frames(response.text)[-1] == ("message", "[DONE]")
    else:
        assert response.headers["content-type"].startswith("application/json")
        choices = response.json()["result"]["choices"]
        assert choices[0]["message"]["content"]
    assert len(inference.calls) == 1


def test_the_stream_field_must_be_a_boolean(auth_settings, tmp_path, monkeypatch):
    client, inference = agent_client(tmp_path, monkeypatch, [])
    with client:
        response = client.post(
            PREFIX + "/chat",
            headers=bearer(auth_settings),
            json=chat_body("Chào", stream="yes"),
        )
    assert response.status_code == 422
    assert inference.calls == []


def test_stream_tool_turn_streams_the_answer_with_results_as_evidence(
    auth_settings, tmp_path, monkeypatch
):
    """/chat/stream: after a tool step the answer streams with attachment and result evidence."""
    client, inference = agent_client(
        tmp_path,
        monkeypatch,
        [call("calc", {"expression": "2+3"}), hand_over()],
    )
    body = chat_body(
        "Tính 2+3 theo ghi chú",
        preset="deep",
        attachments=[{"name": "ghi-chu.txt", "content": "Ghi chú."}],
    )
    with client:
        response = client.post(
            PREFIX + "/chat/stream", headers=bearer(auth_settings), json=body
        )
    parsed = frames(response.text)
    kinds = [event for event, _ in parsed]
    assert kinds[:2] == ["tool_call", "plan.update"]
    assert "tool_result" in kinds and parsed[-1] == ("message", "[DONE]")
    ((_, options),) = inference.calls
    assert options["preset"] == "deep" and options["product"] is True
    result, attached = options["evidence"]
    assert attached == "Attached file: ghi-chu.txt\n\nGhi chú.".encode()
    assert result.startswith(b"Tool result: calc (completed):")
    assert b"5" in result
    assert options["required_evidence"] == (0,)


@pytest.mark.parametrize("files", [4, 10])
def test_a_tool_runs_beside_every_file_a_message_may_carry(
    auth_settings, tmp_path, monkeypatch, files
):
    """Results have places of their own, so the loop runs with four and with ten files."""
    body = chat_body(
        "Tính 2+3",
        preset="deep",
        attachments=[
            {"name": f"{index}.txt", "content": "x"} for index in range(files)
        ],
    )
    for path in ("/chat", "/chat/stream"):
        client, inference = agent_client(route_dir(tmp_path, path), monkeypatch, [])
        actions = [call("calc", {"expression": "2+3"}), answer("5")]
        seen = record_actions(inference, actions)
        with client:
            response = client.post(
                PREFIX + path, headers=bearer(auth_settings), json=body
            )
        assert response.status_code == 200, response.text
        assert len(seen) == 2
        assert all(len(options["evidence"]) == files for options in seen)
        if path == "/chat":
            (step,) = response.json()["agent_steps"]
            assert step["tool"] == "calc"
        else:
            assert frames(response.text)[-1] == ("message", "[DONE]")


def test_a_blank_step_keeps_its_code_on_either_route(
    auth_settings, tmp_path, monkeypatch
):
    """A step with neither an answer nor a call ends the turn with one finite code."""
    for path in ("/chat", "/chat/stream"):
        client, inference = agent_client(
            route_dir(tmp_path, path), monkeypatch, [answer(" ")]
        )
        with client:
            response = client.post(
                PREFIX + path, headers=bearer(auth_settings), json=chat_body("Chào")
            )
        assert inference.calls == []
        if path == "/chat":
            assert response.status_code == 422
            assert response.json()["detail"]["code"] == "agent_invalid_action"
        else:
            event, data = frames(response.text)[-1]
            assert (event, json.loads(data)["code"]) == (
                "error",
                "agent_invalid_action",
            )


# --- a structured call and a cut step ----------------------------------------------------------


@pytest.mark.asyncio
async def test_plan_applies_the_output_cap_to_the_request():
    """max_output_tokens lowers the llama max_tokens of the structured request only."""
    import httpx

    from apps.harness.inference import ProductInference

    sent = {}

    def handler(request):
        if request.url.path.endswith("/chat/completions"):
            sent["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": json.dumps({"ok": True})},
                        }
                    ]
                },
            )
        return httpx.Response(404)

    inference = ProductInference(transport=httpx.MockTransport(handler))

    async def prepare(messages, **options):
        gateway = type(
            "G",
            (),
            {"model_id": "m", "base_url": "http://core", "_timeout": lambda self: 5},
        )()
        return gateway, messages, {"preset_selected": "fast", "input_tokens": 10}

    inference.prepare = prepare
    raw, _ = await inference.plan(
        [{"role": "user", "content": "hi"}], schema={}, max_output_tokens=512
    )
    assert json.loads(raw) == {"ok": True}
    assert sent["body"]["max_tokens"] == 512


def incomplete_actions(inference, actions):
    """Script agent steps; "incomplete" raises the failure of a step cut by its length."""
    queue = list(actions)

    async def agent_call(messages, *, tools=(), **options):
        inference.catalogs.append([item["function"]["name"] for item in tools])
        item = queue.pop(0)
        if item == "incomplete":
            raise IncompleteCompletion("INCOMPLETE", "Mùa thu", capped=True)
        return item

    inference.agent_call = agent_call


def test_incomplete_decision_falls_back_to_the_normal_answer_path(
    auth_settings, tmp_path, monkeypatch
):
    """Regression (round 2): a step that hit the fast output cap failed the whole turn.

    'Viết một bài văn dài' with preset deep must still be answered on the deep answer path,
    with the ``agent_decision`` marker.
    """
    essay = chat_body(
        "Viết một bài văn dài khoảng 3000 chữ về mùa thu Hà Nội.", preset="deep"
    )
    for path in ("/chat", "/chat/stream"):
        client, inference = agent_client(route_dir(tmp_path, path), monkeypatch, [])
        incomplete_actions(inference, ["incomplete"])
        with client:
            response = client.post(
                PREFIX + path, headers=bearer(auth_settings), json=essay
            )
        assert response.status_code == 200, response.text
        ((messages, options),) = inference.calls
        assert messages == essay["messages"] and options["preset"] == "deep"
        assert "evidence" not in options
        if path == "/chat":
            reply = response.json()
            assert (
                reply["result"]["choices"][0]["message"]["content"] == "fixture answer"
            )
            assert reply["context"]["agent_decision"] == "incomplete"
            assert reply["agent_steps"] == []
        else:
            parsed = frames(response.text)
            assert parsed[-1] == ("message", "[DONE]")
            assert all(event != "error" for event, _ in parsed)


def test_stream_context_frame_carries_an_incomplete_decision(
    auth_settings, tmp_path, monkeypatch
):
    """Round-2 review: the stream must not hide that the decision call did not finish.

    The web UI reads the product context frame; ``agent_decision`` joins it (no new event
    type), and a finished decision leaves the frame exactly as the product stream sent it.
    """
    for case, (scripted, expected) in enumerate(
        (
            (["incomplete"], "incomplete"),
            ([hand_over()], None),
        )
    ):
        client, inference = agent_client(
            route_dir(tmp_path, f"stream-{case}"),
            monkeypatch,
            [],
        )
        incomplete_actions(inference, scripted)

        async def stream(messages, **options):
            inference.calls.append((messages, options))
            yield b'event: context\ndata: {"input_tokens": 10}\n\n'
            yield b'data: {"choices":[{"delta":{"content":"fixture"}}]}\n\n'
            yield b"data: [DONE]\n\n"

        inference.stream = stream
        with client:
            response = client.post(
                PREFIX + "/chat/stream",
                headers=bearer(auth_settings),
                json=chat_body("Lập bảng tính chi tiêu dài"),
            )
        assert response.status_code == 200, response.text
        parsed = frames(response.text)
        (context,) = [json.loads(data) for event, data in parsed if event == "context"]
        assert context.get("agent_decision") == expected
        assert context["input_tokens"] == 10
        assert parsed[-1] == ("message", "[DONE]")


@pytest.mark.parametrize(
    "preset, text, before, rewritten",
    [
        ("fast", "Kể dài về mùa thu Hà Nội.", [], False),
        # The other levels may write more than the step could.
        ("balanced", "Kể dài về mùa thu Hà Nội.", [], True),
        ("auto", "Kể dài về mùa thu Hà Nội.", [], True),
        # A result or an order still needs the route's own answer.
        (
            "fast",
            "2+3 bằng mấy, giải thích dài",
            [call("calc", {"expression": "2+3"})],
            True,
        ),
        ("fast", "Tạo file Word nội quy lớp học", [], True),
    ],
)
def test_a_cut_plain_answer_is_not_written_twice(
    auth_settings, tmp_path, monkeypatch, preset, text, before, rewritten
):
    """At level fast the second writing has the same limit, so the first one is sent."""
    client, inference = agent_client(tmp_path, monkeypatch, [])
    incomplete_actions(inference, [*before, "incomplete"])
    with client:
        response = client.post(
            PREFIX + "/chat/stream",
            headers=bearer(auth_settings),
            json=chat_body(text, preset=preset),
        )
    parsed = frames(response.text)
    assert bool(inference.calls) == rewritten
    if rewritten:
        assert "Mùa thu" not in routes.stream_delta_text(response.content)
        return
    assert routes.stream_delta_text(response.content) == "Mùa thu"
    ((event, data),) = [item for item in parsed if item[0] == "error"]
    assert json.loads(data)["code"] == "incomplete_completion"
    assert parsed[-1] == (event, data)


def test_with_agent_decision_leaves_other_frames_unchanged():
    token = b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n'
    assert routes.with_agent_decision(token, "incomplete") is token
    broken = b"event: context\ndata: {not json\n\n"
    assert routes.with_agent_decision(broken, "incomplete") is broken
    listed = b"event: context\ndata: [1]\n\n"
    assert routes.with_agent_decision(listed, "incomplete") is listed


def test_incomplete_decision_after_a_tool_step_keeps_its_result(
    auth_settings, tmp_path, monkeypatch
):
    """The results gathered before an unfinished decision still reach the answer."""
    client, inference = agent_client(tmp_path, monkeypatch, [])
    incomplete_actions(inference, [call("calc", {"expression": "2+3"}), "incomplete"])
    with client:
        response = client.post(
            PREFIX + "/chat", headers=bearer(auth_settings), json=chat_body("Tính 2+3")
        )
    assert response.status_code == 200, response.text
    reply = response.json()
    assert reply["agent_steps"] == [
        {"index": "0.0", "tool": "calc", "state": "completed"}
    ]
    assert reply["context"]["agent_decision"] == "incomplete"
    ((_, options),) = inference.calls
    assert options["evidence"][0].startswith(b"Tool result: calc (completed):")
    assert options["required_evidence"] == (0,)


def test_strict_loop_keeps_an_incomplete_decision_a_failure():
    """TPE-2's strict loop measures an unfinished decision instead of hiding it."""

    class Inference:
        async def agent_call(self, *args, **kwargs):
            raise IncompleteCompletion("INCOMPLETE")

    class Registry:
        def catalog(self):
            return CATALOG

    with pytest.raises(IncompleteCompletion):
        asyncio.run(AgentLoop(Inference(), Registry()).run([]))
    result = asyncio.run(
        AgentLoop(
            Inference(),
            Registry(),
            incomplete=(IncompleteCompletion,),
        ).run([])
    )
    assert (result.decision, result.answer, result.steps) == ("incomplete", "", [])
    with pytest.raises(ValueError, match="invalid_incomplete_errors"):
        AgentLoop(Inference(), Registry(), incomplete=("x",))


# --- step failure codes ------------------------------------------------------------------------


def test_invalid_tool_args_keep_their_code():
    """Regression (audit 33): a validator's ValueError('invalid_tool_args') read as tool_failed."""

    class Registry:
        def catalog(self):
            return CATALOG

        def get(self, name):
            return SimpleNamespace(name="calc", effect="R")

        async def execute(self, name, args):
            raise ValueError("invalid_tool_args")

    class Inference:
        def __init__(self):
            self.actions = [call("calc", {"expression": "x"}), answer("Lỗi.")]

        async def agent_call(self, *args, **kwargs):
            return self.actions.pop(0)

    result = asyncio.run(
        AgentLoop(Inference(), Registry()).run([{"role": "user", "content": "x"}])
    )
    assert result.observations[0].code == "invalid_tool_args"
    assert failure_code(ValueError("other")) == "tool_failed"
    assert failure_code(RuntimeError("x")) == "tool_failed"
    coded = RuntimeError("web_fetch_url_invalid")
    coded.code = "web_fetch_url_invalid"
    assert failure_code(coded) == "web_fetch_url_invalid"
