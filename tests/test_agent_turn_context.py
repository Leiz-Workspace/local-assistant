"""O2 agent turns see the turn's attachments, file ids, memory and skill, and answer on the normal path."""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_harness_chat_stream import frames

from apps.harness import routes
from apps.harness.inference import (
    ACTION_POLICY,
    CREATE_ACTION_POLICY,
    EVIDENCE_SLOTS,
    IncompleteCompletion,
    ProductInference,
    action_required_evidence,
    build_action_request,
)
from src.application.services import context_composer
from src.application.services.agent_loop import (
    ActionAnswer,
    AgentLoop,
    AgentResult,
    ToolObservation,
    build_action_schema,
    failure_code,
    parse_action,
    AgentError,
)
from src.infrastructure.skill_library import SkillLibrary
from tests.test_agent_create_tools import agent_client, answer, call
from tests.test_product_harness import PREFIX, bearer

FILE_ID = "6f1c2b8e-3d4a-4b5c-9d6e-7f8091a2b3c4"
CATALOG = (
    {"name": "calc", "effect": "R", "description": "calc", "args": {"type": "object"}},
)
SKILL_LOAD = {
    "name": "skill.load",
    "effect": "R",
    "description": "skill",
    "args": {"type": "object"},
}


class Stop(Exception):
    """Ends a captured prepare() before any network access."""


def capture_prepare(inference):
    """Record the composer options that action() hands to prepare(), then stop."""
    seen = {}

    async def prepare(messages, **options):
        seen["messages"], seen["options"] = messages, options
        raise Stop

    inference.prepare = prepare
    return seen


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
    """Replace the scripted action with one that also records its options."""
    seen, queue = [], list(actions)

    async def action(messages, *, catalog=(), **options):
        seen.append(dict(options, catalog=[item["name"] for item in catalog]))
        return json.dumps(queue.pop(0), ensure_ascii=False)

    inference.action = action
    return seen


# --- the action request ------------------------------------------------------------------------


def test_action_request_reserves_attachment_slots_then_latest_observations():
    """Attachments reserve their slots; the latest observations fill the rest and come first."""
    attachments = [f"Attached file: {index}.txt\n\nx".encode() for index in range(3)]
    observations = [f"obs {index}" for index in range(3)]
    _, _, evidence = build_action_request(
        [{"role": "user", "content": "q"}],
        catalog=CATALOG,
        observations=observations,
        attachments=attachments,
    )
    assert len(evidence) == EVIDENCE_SLOTS and evidence[0].endswith(b"obs 2")
    assert evidence[1:] == attachments
    assert action_required_evidence(observations, attachments) == (0,)
    four = attachments + [b"Attached file: 3.txt\n\nx"]
    _, _, evidence = build_action_request(
        [{"role": "user", "content": "q"}],
        observations=observations,
        attachments=four,
    )
    assert evidence == four
    assert action_required_evidence(observations, four) == ()
    assert action_required_evidence([], attachments) == ()
    assert action_required_evidence(observations * 2) == (3,)
    with pytest.raises(ValueError, match="evidence_limit"):
        build_action_request(
            [{"role": "user", "content": "q"}], attachments=four + [b"x"]
        )


def test_turn_without_context_keeps_the_measured_request():
    """No attachments, memory or skill: the same content, grammar and evidence as measured."""
    messages = [{"role": "user", "content": "Tính 2+3"}]
    observations = [f"obs {index}" for index in range(6)]
    plain = build_action_request(messages, catalog=CATALOG, observations=observations)
    empty = build_action_request(
        messages, catalog=CATALOG, observations=observations, attachments=()
    )
    assert plain == empty
    assert len(plain[2]) == 4 and plain[2][0].endswith(b"obs 2")
    assert plain[0][-1]["content"].startswith("Tính 2+3\n\n[Host: action policy]")
    assert ACTION_POLICY in plain[0][-1]["content"]


def test_skill_catalog_hint_only_when_skill_load_is_offered():
    """The hint names skill.load, so a step whose grammar lacks it never shows it."""
    skills = [{"name": "sheet-helper", "description": "Bảng tính"}]
    messages = [{"role": "user", "content": "q"}]
    without, _, _ = build_action_request(
        messages, catalog=CATALOG, skill_catalog=skills
    )
    assert "skill.load" not in without[-1]["content"]
    assert "sheet-helper" not in without[-1]["content"]
    offered, _, _ = build_action_request(
        messages, catalog=CATALOG + (SKILL_LOAD,), skill_catalog=skills
    )
    assert "[Host: installed skills" in offered[-1]["content"]
    assert "sheet-helper" in offered[-1]["content"]


@pytest.mark.asyncio
async def test_action_forwards_attachments_memory_and_skill_to_the_composer():
    """Regression (audit 6/30/49): action() used to drop the attachment, memory and skill."""
    inference = ProductInference()
    seen = capture_prepare(inference)
    skill = SimpleNamespace(identifier="sheet-helper")
    with pytest.raises(Stop):
        await inference.action(
            [{"role": "user", "content": "Tóm tắt tệp đính kèm"}],
            catalog=(),
            evidence=[b"Attached file: hopdong.txt\n\nDieu 1 SECRETMARK"],
            memory="Chủ sở hữu thích câu trả lời ngắn. MEMMARK",
            skill=skill,
            preset="deep",
        )
    options = seen["options"]
    assert options["evidence"] == [b"Attached file: hopdong.txt\n\nDieu 1 SECRETMARK"]
    assert options["memory"].endswith("MEMMARK")
    assert options["skill"] is skill
    # The decision step stays the bounded fast plan whatever the chat preset is.
    assert options["preset"] == "fast"


@pytest.mark.asyncio
async def test_action_prefers_the_file_id_attachments_and_keeps_observation_slots():
    """The O2 attachment blocks (with file ids) go first; observations fill free slots."""
    inference = ProductInference()
    seen = capture_prepare(inference)
    kept = f"Attached file: a.pdf (file_id={FILE_ID})\n\nnội dung".encode()
    with pytest.raises(Stop):
        await inference.action(
            [{"role": "user", "content": "q"}],
            catalog=CATALOG,
            observations=["obs 0", "obs 1"],
            evidence=[b"Attached file: a.pdf\n\nnoi dung"],
            attachments=[kept],
        )
    evidence = seen["options"]["evidence"]
    assert len(evidence) == 3 and evidence[2] == kept
    assert evidence[0].endswith(b"obs 0") and evidence[1].endswith(b"obs 1")
    # The latest observation must reach the decision (audit round 2: attachment ordering).
    assert seen["options"]["required_evidence"] == (1,)
    assert seen["options"]["memory"] is None and seen["options"]["skill"] is None


async def byte_tokens(messages):
    """A deterministic token counter: four UTF-8 bytes per token."""
    return sum(len(item["content"].encode()) for item in messages) // 4


@pytest.mark.asyncio
async def test_latest_observation_outranks_large_attachments_under_the_token_budget(
    monkeypatch,
):
    """Regression (round 2): large attachments used to push the latest file.grep result out.

    With attachments first the composer fitted them and silently omitted the observation, so
    the model repeated the call. The observation now comes first and is required.
    """
    monkeypatch.setattr(context_composer, "require_current_binding", lambda: None)
    attachments = [
        ("Attached file: a0.txt (file_id=x)\n\n" + "x" * 65000).encode(),
        ("Attached file: a1.txt (file_id=y)\n\n" + "y" * 60000).encode(),
    ]
    observations = [
        ToolObservation(
            "0", "file.grep", "completed", None, "Bên B: Nguyễn Văn A " * 50
        )
    ]
    content, _, evidence = build_action_request(
        [{"role": "user", "content": "Bên B tên gì?"}],
        catalog=[],
        observations=observations,
        attachments=attachments,
    )

    async def omitted(blocks):
        _, report = await context_composer.compose_context(
            content, count_tokens=byte_tokens, preset="fast", evidence=blocks
        )
        return {entry["index"] for entry in report["omitted_evidence"]}

    (required,) = action_required_evidence(observations, attachments)
    assert evidence[required].endswith(("Bên B: Nguyễn Văn A " * 50).encode())
    # The old attachments-first order dropped the observation (index 2) without an error.
    assert await omitted([*evidence[1:], evidence[0]]) == {2}
    # An attachment gives way, never the result of the call the model just made.
    assert await omitted(evidence) == {2} and required == 0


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


def test_four_attachments_leave_no_room_for_a_tool_result():
    """The result must reach the answer; with four attachments the turn is refused, not cut."""
    turn = {"evidence": [b"A1", b"A2", b"A3", b"A4"]}
    agent = AgentResult("x", [{"index": 0}], [observation()], [])
    with pytest.raises(routes.HarnessError) as raised:
        routes.agent_answer_options(turn, agent)
    assert (raised.value.code, raised.value.status) == ("tool_evidence_full", 409)
    assert routes.stream_error_code(raised.value, False, True) == "tool_evidence_full"


# --- through the authenticated routes ----------------------------------------------------------


def chat_body(text, **extra):
    return {"messages": [{"role": "user", "content": text}], **extra}


def route_dir(tmp_path, path):
    """A fresh directory per route, so one test can compose the app twice."""
    folder = tmp_path / path.strip("/").replace("/", "-")
    folder.mkdir()
    return folder


def test_chat_agent_turn_sees_attachment_file_id_and_memory(
    auth_settings, tmp_path, monkeypatch
):
    """The O2 action gets the attachment with its file_id and the owner memory (audit 6/30/49)."""
    client, inference = agent_client(tmp_path, monkeypatch, [], documents=False)
    seen = record_actions(inference, [answer("Tóm tắt.")])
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
    # A no-tool turn then answers on the normal path with the user's preset.
    reply = response.json()
    assert reply["result"]["choices"][0]["message"]["content"] == "fixture answer"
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


def skill_client(tmp_path, monkeypatch, *names, catalog=True):
    """An O2 client whose SKILL.md library reads only a temp user root."""
    if catalog:
        monkeypatch.setenv("ASSISTANT_SKILL_CATALOG", "1")
    else:
        monkeypatch.delenv("ASSISTANT_SKILL_CATALOG", raising=False)
    client, inference = agent_client(tmp_path, monkeypatch, [], documents=False)
    root = write_skills(tmp_path / "config" / "aevra" / "skills", *names)
    return client, inference, SkillLibrary(config_root=root)


def test_selected_skill_is_honoured_on_an_agent_turn(
    auth_settings, tmp_path, monkeypatch
):
    """Regression (audit 7): run_agent used to replace the selected skill with None.

    ADR-210 §6: the selected SKILL.md skill is in the policy, so it is left out of the
    skill.load enum and the catalog; the other skills are offered one place beyond the cap.
    """
    client, inference, library = skill_client(
        tmp_path, monkeypatch, "formal-email", "minutes"
    )
    seen = record_actions(inference, [answer("Theo kỹ năng.")])
    with client:
        client.app.state.product_harness.skill_library = library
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
    assert options["catalog"][-1] == "skill.load"
    assert len(options["catalog"]) == 9
    assert [row.name for row in options["skill_catalog"]] == ["minutes"]
    content, schema, _ = build_action_request(
        [{"role": "user", "content": "Đọc nguồn"}],
        catalog=[{"name": name} for name in options["catalog"]],
        skill_catalog=options["skill_catalog"],
    )
    assert "use skill.load to disclose a body" in content[-1]["content"]
    assert '"minutes"' in content[-1]["content"]
    assert '"formal-email"' not in content[-1]["content"]
    assert "skill.load" in json.dumps(schema)
    ((_, final),) = inference.calls
    assert final["skill"].entry.name == "formal-email"


@pytest.mark.parametrize(
    "names,catalog,selected",
    [
        (("formal-email",), True, True),  # the only skill is the selected one
        (("formal-email", "minutes"), False, True),  # ASSISTANT_SKILL_CATALOG off
        (("formal-email", "minutes"), False, False),
    ],
)
def test_no_skill_load_without_another_loadable_skill_or_with_the_flag_off(
    auth_settings, tmp_path, monkeypatch, names, catalog, selected
):
    """The measured 8-entry catalog stays when nothing else is loadable (R10)."""
    client, inference, library = skill_client(
        tmp_path, monkeypatch, *names, catalog=catalog
    )
    seen = record_actions(inference, [answer("Xong.")])
    extra = {"skill": {"scope": "user", "name": "formal-email"}} if selected else {}
    with client:
        client.app.state.product_harness.skill_library = library
        response = client.post(
            PREFIX + "/chat",
            headers=bearer(auth_settings),
            json=chat_body("Đọc nguồn", **extra),
        )
    assert response.status_code == 200, response.text
    (options,) = seen
    assert "skill.load" not in options["catalog"]
    assert len(options["catalog"]) == 8
    assert tuple(options["skill_catalog"]) == ()


def test_a_skill_loaded_by_the_model_reaches_the_answer_policy(
    auth_settings, tmp_path, monkeypatch
):
    """skill.load on a catalog turn: the body goes to the answer's policy (§6.4)."""
    client, inference, library = skill_client(tmp_path, monkeypatch, "minutes")
    record_actions(
        inference, [call("skill.load", {"name": "minutes"}), answer("Theo skill.")]
    )
    with client:
        client.app.state.product_harness.skill_library = library
        response = client.post(
            PREFIX + "/chat",
            headers=bearer(auth_settings),
            json=chat_body("Viết biên bản họp"),
        )
    assert response.status_code == 200, response.text
    ((_, final),) = inference.calls
    (loaded,) = final["skill"]
    assert loaded.entry.name == "minutes"
    assert "Cách làm minutes." in loaded.instructions
    rows = [item.decode() for item in final["evidence"]]
    assert rows[0] == (
        "Tool result: skill.load (completed):\n"
        "[Host: skill minutes loaded; its text is above]"
    )


def test_stream_no_tool_turn_streams_the_normal_answer_with_the_preset(
    auth_settings, tmp_path, monkeypatch
):
    """/chat/stream: a no-tool decision streams the ordinary answer, token frames included."""
    client, inference = agent_client(
        tmp_path, monkeypatch, [answer("Chào bạn.")], documents=False
    )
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
    # The action's JSON answer text is not shown; the product stream's tokens are.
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
    client, inference = agent_client(
        tmp_path, monkeypatch, [answer("Chào bạn.")], documents=False
    )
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
    client, inference = agent_client(tmp_path, monkeypatch, [], documents=False)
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
        [call("calc", {"expression": "2+3"}), answer("5")],
        documents=False,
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


def test_four_attachments_answer_on_the_normal_path_without_the_loop(
    auth_settings, tmp_path, monkeypatch
):
    """No evidence slot would be left for a tool result, so the loop does not run at all."""
    body = chat_body(
        "Tính 2+3",
        preset="deep",
        attachments=[{"name": f"{index}.txt", "content": "x"} for index in range(4)],
    )
    for path in ("/chat", "/chat/stream"):
        client, inference = agent_client(
            route_dir(tmp_path, path),
            monkeypatch,
            [call("calc", {"expression": "2+3"}), answer("5")],
            documents=False,
        )
        seen = record_actions(inference, [])
        with client:
            response = client.post(
                PREFIX + path, headers=bearer(auth_settings), json=body
            )
        assert response.status_code == 200, response.text
        assert seen == []
        ((_, options),) = inference.calls
        assert options["preset"] == "deep" and len(options["evidence"]) == 4
        if path == "/chat":
            assert "agent_steps" not in response.json()
        else:
            assert frames(response.text)[-1] == ("message", "[DONE]")


def test_whitespace_answer_is_a_no_tool_decision_on_the_product_path(
    auth_settings, tmp_path, monkeypatch
):
    """Regression (round 2): a blank note failed the turn though the reply is written later."""
    for path in ("/chat", "/chat/stream"):
        client, inference = agent_client(
            route_dir(tmp_path, path), monkeypatch, [answer(" ")], documents=False
        )
        with client:
            response = client.post(
                PREFIX + path, headers=bearer(auth_settings), json=chat_body("Chào")
            )
        assert response.status_code == 200, response.text
        ((messages, options),) = inference.calls
        assert messages == [{"role": "user", "content": "Chào"}]
        assert "evidence" not in options
        if path == "/chat":
            reply = response.json()
            assert (
                reply["result"]["choices"][0]["message"]["content"] == "fixture answer"
            )
            assert reply["agent_steps"] == []
            assert "agent_decision" not in reply["context"]
        else:
            assert frames(response.text)[-1] == ("message", "[DONE]")
    # TPE-2 scores the note, so the strict parser still refuses a blank one.
    with pytest.raises(AgentError, match="agent_answer_invalid"):
        parse_action('{"action":{"answer":{"text":"\\n"}}}')
    assert parse_action(
        '{"action":{"answer":{"text":"\\n"}}}', decision_only=True
    ) == ActionAnswer("\n")


def test_malformed_answer_keeps_its_code_on_the_stream(
    auth_settings, tmp_path, monkeypatch
):
    """Regression (audit 14): the stream reported agent_answer_invalid as inference_unavailable."""
    malformed = {"action": {"answer": {"text": ["Chào"]}}}
    for path in ("/chat", "/chat/stream"):
        client, _ = agent_client(
            route_dir(tmp_path, path), monkeypatch, [malformed], documents=False
        )
        with client:
            response = client.post(
                PREFIX + path, headers=bearer(auth_settings), json=chat_body("Chào")
            )
        if path == "/chat":
            assert response.status_code == 422
            assert response.json()["detail"]["code"] == "agent_answer_invalid"
        else:
            event, data = frames(response.text)[-1]
            assert (event, json.loads(data)["code"]) == (
                "error",
                "agent_answer_invalid",
            )


# --- the decision call only decides ------------------------------------------------------------


def test_decision_call_keeps_the_measured_request_and_caps_its_output():
    """The measured answer grammar and policy stay; an output cap ends a long no-tool answer.

    A bounded "short note" grammar plus policy rule made CORE answer instead of calling tools
    on TPE-2 (2026-12-04), so the decision is bounded by output tokens instead.
    """
    from apps.harness.inference import (
        CREATE_DECISION_TOKENS,
        DECISION_TOKENS,
        decision_tokens,
    )

    schema = build_action_schema(CATALOG)
    (_, answer_variant) = schema["properties"]["action"]["anyOf"]
    text = answer_variant["properties"]["answer"]["properties"]["text"]
    assert text == {"type": "string", "minLength": 1}
    for policy in (ACTION_POLICY, CREATE_ACTION_POLICY):
        assert "short note" not in policy and "ghi chú ngắn" not in policy
    assert decision_tokens(CATALOG) == DECISION_TOKENS == 512
    creating = [
        *CATALOG,
        {"name": "doc.create_docx", "effect": "A", "description": "w"},
    ]
    # A creation request can exceed 2000 tokens; its catalogs keep the fast plan budget.
    assert decision_tokens(creating) is CREATE_DECISION_TOKENS is None
    long_answer = "x" * 5000
    assert parse_action(json.dumps(answer(long_answer))) == ActionAnswer(long_answer)
    with pytest.raises(AgentError, match="agent_answer_invalid"):
        parse_action(json.dumps(answer("   ")))
    assert parse_action(json.dumps(answer("   ")), decision_only=True).text == "   "


@pytest.mark.asyncio
async def test_plan_applies_the_output_cap_to_the_request():
    """max_output_tokens lowers the llama max_tokens of the decision request only."""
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
                            "message": {"content": json.dumps(answer("ok"))},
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
    assert json.loads(raw) == answer("ok")
    assert sent["body"]["max_tokens"] == 512


ANSWER_CUT = '{"action":{"answer":{"text":"Mùa thu Hà Nội'
CALL_CUT = '{"action":{"call":{"tool":"calc","args":{"expression":"1+'


def incomplete_actions(inference, actions):
    """Script actions; "incomplete" (or ("incomplete", partial)) raises a length failure."""
    queue = list(actions)

    async def action(messages, *, catalog=(), **options):
        inference.catalogs.append([item["name"] for item in catalog])
        item = queue.pop(0)
        if item == "incomplete":
            raise IncompleteCompletion("INCOMPLETE")
        if isinstance(item, tuple) and item[0] == "incomplete":
            raise IncompleteCompletion("INCOMPLETE", item[1], capped=True)
        return json.dumps(item, ensure_ascii=False)

    inference.action = action


@pytest.mark.parametrize(
    ("scripted", "expected"),
    [
        (("incomplete", ANSWER_CUT), None),
        (("incomplete", CALL_CUT), "incomplete"),
        ("incomplete", "incomplete"),
    ],
)
def test_incomplete_decision_falls_back_to_the_normal_answer_path(
    auth_settings, tmp_path, monkeypatch, scripted, expected
):
    """Regression (round 2): a decision that hit the fast output cap failed the whole turn.

    'Viết một bài văn dài' with preset deep must still be answered on the deep answer path.
    Round 3: a decision cut inside the answer variant had already chosen "no tool", so it
    carries no ``agent_decision`` marker; a cut call or an unknown prefix keeps it.
    """
    essay = chat_body(
        "Viết một bài văn dài khoảng 3000 chữ về mùa thu Hà Nội.", preset="deep"
    )
    for path in ("/chat", "/chat/stream"):
        client, inference = agent_client(
            route_dir(tmp_path, path), monkeypatch, [], documents=False
        )
        incomplete_actions(inference, [scripted])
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
            assert reply["context"].get("agent_decision") == expected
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
            ([("incomplete", CALL_CUT)], "incomplete"),
            ([("incomplete", ANSWER_CUT)], None),
            ([answer("ok")], None),
        )
    ):
        client, inference = agent_client(
            route_dir(tmp_path, f"stream-{case}"),
            monkeypatch,
            [],
            documents=False,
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
    client, inference = agent_client(tmp_path, monkeypatch, [], documents=False)
    incomplete_actions(inference, [call("calc", {"expression": "2+3"}), "incomplete"])
    with client:
        response = client.post(
            PREFIX + "/chat", headers=bearer(auth_settings), json=chat_body("Tính 2+3")
        )
    assert response.status_code == 200, response.text
    reply = response.json()
    assert reply["agent_steps"] == [{"index": 0, "tool": "calc", "state": "completed"}]
    assert reply["context"]["agent_decision"] == "incomplete"
    ((_, options),) = inference.calls
    assert options["evidence"][0].startswith(b"Tool result: calc (completed):")
    assert options["required_evidence"] == (0,)


def test_strict_loop_keeps_an_incomplete_decision_a_failure():
    """TPE-2's strict loop measures an unfinished decision instead of hiding it."""

    class Inference:
        async def action(self, *args, **kwargs):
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
            decision_only=True,
            incomplete=(IncompleteCompletion,),
        ).run([])
    )
    assert (result.decision, result.answer, result.steps) == ("incomplete", "", [])
    with pytest.raises(ValueError, match="incomplete_requires_decision_only"):
        AgentLoop(Inference(), Registry(), incomplete=(IncompleteCompletion,))
    with pytest.raises(ValueError, match="invalid_incomplete_errors"):
        AgentLoop(Inference(), Registry(), decision_only=True, incomplete=("x",))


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

        async def action(self, *args, **kwargs):
            return json.dumps(self.actions.pop(0))

    result = asyncio.run(
        AgentLoop(Inference(), Registry()).run([{"role": "user", "content": "x"}])
    )
    assert result.observations[0].code == "invalid_tool_args"
    assert failure_code(ValueError("other")) == "tool_failed"
    assert failure_code(RuntimeError("x")) == "tool_failed"
    coded = RuntimeError("web_fetch_url_invalid")
    coded.code = "web_fetch_url_invalid"
    assert failure_code(coded) == "web_fetch_url_invalid"
