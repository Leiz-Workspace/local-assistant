"""Follow-up questions about a picture attached in an earlier message (ADR-201 §2.3)."""

import asyncio
import logging
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.harness import chat_tools, document_tools, earlier_picture_need, routes
from apps.harness.inference import action_required_evidence, build_action_request
from src.application.services.created_files import NO_NEW_FILE_ANSWER
from src.application.services.memory_policy import MemoryTurn
from src.application.services.plan_script import chat_wants_east_asian
from tests.test_agent_create_tools import agent_client, answer
from tests.test_product_harness import PREFIX, bearer

SECRET = "NGOI-NHA-GO-BEN-HO"
PICTURE = {"name": "nha-rieng-tu.jpg", "content": f"(Không có chữ.)\n\n{SECRET}"}


def body(latest="Trong ảnh có mấy người?", previous="Ảnh chụp ngôi nhà.", **fields):
    """A chat request whose picture was attached two messages ago."""
    fields.setdefault("earlier_pictures", [PICTURE])
    return routes.ChatInput(
        messages=[
            {"role": "user", "content": "Mô tả ảnh này"},
            {"role": "assistant", "content": previous},
            {"role": "user", "content": latest},
        ],
        **fields,
    )


@pytest.mark.parametrize(
    "latest",
    [
        "Trong ảnh có mấy người, và ảnh này chụp ở đâu?",
        "co may nguoi",
        "Màu gì?",
        "Bức tranh vẽ gì?",
        "Ảnh này là ảnh chụp hay tranh vẽ?",
        "Xuất ra Excel",
        "Viết file Word thông báo họp, chèn ảnh minh họa",
        "/docx Tả bức ảnh trên",
    ],
)
def test_a_follow_up_reads_the_earlier_picture(latest):
    (picture,) = routes.earlier_pictures(body(latest))
    raw = routes.earlier_picture_evidence(picture).decode()
    assert raw == (
        "Picture the user attached in an earlier message, for questions about it only: "
        "nha-rieng-tu.jpg\n\n" + PICTURE["content"]
    )


@pytest.mark.parametrize(
    "latest", ["Cảm ơn bạn", "cam on nhe", "Chào bạn!", "Thank you very much"]
)
def test_thanks_and_greetings_do_not_read_the_earlier_picture(latest):
    assert routes.earlier_pictures(body(latest)) == ()


@pytest.mark.parametrize(
    "latest", ["Có, cảm ơn", "ok", "Cảm ơn, còn mái nhà màu gì?", "Bạn thấy gì?", "?"]
)
def test_an_answer_or_a_question_still_reads_the_earlier_picture(latest):
    assert len(routes.earlier_pictures(body(latest))) == 1


def test_the_image_command_does_not_read_the_earlier_picture():
    assert routes.earlier_pictures(body("/image một tô phở giống ảnh trên")) == ()


class Asked:
    """Inference whose closed question gets one scripted reply."""

    def __init__(self, reply):
        self.reply, self.calls = reply, []

    async def plan(self, messages, *, schema, evidence=(), **options):
        self.calls.append((messages, schema, evidence))
        if isinstance(self.reply, BaseException):
            raise self.reply
        return self.reply, {}


OWN = b"Attached file: a.txt\n\nown"
OLD = routes.earlier_picture_evidence(routes.ChatAttachment(**PICTURE))


def tool_call(evidence=(OWN, OLD)):
    messages = (
        {"role": "assistant", "content": "Bạn muốn tạo file Excel từ ảnh này không?"},
        {"role": "user", "content": ""},
    )
    return SimpleNamespace(evidence=evidence, messages=messages, identifier=uuid4())


@pytest.mark.parametrize(
    "reply, kept",
    [
        ('{"needs_picture": true}', (OWN, OLD)),
        ('{"needs_picture": false}', (OWN,)),
        ('{"needs_picture": "true"}', (OWN,)),
        ("[]", (OWN,)),
        ("not json", (OWN,)),
        (RuntimeError(SECRET), (OWN,)),
        (TimeoutError(), (OWN,)),
    ],
)
def test_the_model_says_whether_a_file_needs_the_picture(reply, kept, caplog):
    caplog.set_level(logging.INFO)
    asked, call = Asked(reply), tool_call()
    asyncio.run(earlier_picture_need.keep_needed_pictures(asked, call, "Có"))
    assert tuple(call.evidence) == kept
    ((messages, _, evidence),) = asked.calls
    assert "từ ảnh này không?" in messages[0]["content"]
    assert '"user_request": "Có"' in messages[0]["content"]
    assert evidence == (OLD,)
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert SECRET not in logged and "nha-rieng-tu" not in logged


def test_nothing_is_asked_without_an_earlier_picture():
    asked, call = Asked("{}"), tool_call((OWN,))
    asyncio.run(earlier_picture_need.keep_needed_pictures(asked, call, "Có"))
    assert call.evidence == (OWN,) and asked.calls == []


def test_a_cancelled_question_stops_the_turn():
    asked = Asked(asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(earlier_picture_need.keep_needed_pictures(asked, tool_call(), "x"))


def test_a_long_picture_is_shortened_for_the_question_only():
    long = routes.earlier_picture_evidence(
        routes.ChatAttachment(name="a.jpg", content="ạ" * 9000)
    )
    asked, call = Asked('{"needs_picture": true}'), tool_call((long,))
    asyncio.run(earlier_picture_need.keep_needed_pictures(asked, call, "Có"))
    assert call.evidence == (long,)
    assert len(asked.calls[0][2][0].decode()) < 1400


@pytest.mark.parametrize("needed", [True, False])
def test_a_file_is_planned_with_the_picture_only_when_needed(needed, monkeypatch):
    seen_evidence = []

    async def write_plan(tools, owner, call, kind, images, chosen=None):
        seen_evidence.append(tuple(call.evidence))
        raise document_tools.CreationFailure("stop")

    async def no_cost_list(tools, call):
        seen_evidence.append(tuple(call.evidence))

    asked = Asked('{"needs_picture": %s}' % str(needed).lower())
    monkeypatch.setattr(document_tools, "write_plan", write_plan)
    monkeypatch.setattr(document_tools, "cost_plan", no_cost_list)
    monkeypatch.setattr("apps.harness.sheet_files.templated_sheet", no_cost_list)
    monkeypatch.setattr(document_tools, "planner", lambda tools: asked)
    call = chat_tools.ToolCall(
        "xlsx", "Bảng chi phí", messages=({"role": "user", "content": ""},)
    )
    call.evidence = (OLD,)
    tools = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    with pytest.raises(document_tools.CreationFailure):
        asyncio.run(document_tools.planned_file(tools, uuid4(), call, "xlsx"))
    # Every step that plans the sheet sees the same evidence.
    assert seen_evidence == [(OLD,) if needed else ()] * 3


def test_a_creation_command_hands_the_picture_to_its_plan():
    service = SimpleNamespace(tools_authorized=True, profile="core")
    state = SimpleNamespace(chat_tools=object())
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    for text, count in (("/docx Tả bức ảnh trên", 1), ("/image một tô phở", 0)):
        call, _ = routes.tool_turn(body(text), request, service, None)
        assert len(call.evidence) == count
        assert call.attachments == call.attachment_ids == ()


def seen(name, text):
    """One completed read of an agent turn."""
    return SimpleNamespace(tool=name, state="completed", text=text, code=None)


@pytest.mark.parametrize("results, pictures", [(1, 2), (2, 2), (3, 1), (4, 0), (5, 0)])
def test_tool_results_take_their_slots_before_earlier_pictures(
    monkeypatch, results, pictures
):
    monkeypatch.setattr(routes, "observation_evidence", lambda item: item.text.encode())
    two = body(earlier_pictures=[PICTURE, {"name": "b.jpg", "content": "b"}])
    old = [routes.earlier_picture_evidence(item) for item in two.earlier_pictures]
    reads = [seen("web.fetch", f"PAGE{i}") for i in range(results)]
    agent = SimpleNamespace(steps=reads, observations=reads, loaded_skills=())
    evidence = routes.agent_answer_options({"evidence": old}, agent)["evidence"]
    assert evidence[0] == f"PAGE{results - 1}".encode()
    assert len(evidence) == min(4, results + 2)
    assert sum(item in old for item in evidence) == pictures
    assert all(item in old for item in evidence[len(evidence) - pictures :])

    messages = [{"role": "user", "content": "So sánh"}]
    _, _, decided = build_action_request(
        messages, catalog=(), observations=reads, attachments=old
    )
    (latest,) = action_required_evidence(reads, old)
    assert f"PAGE{results - 1}".encode() in decided[latest]
    assert sum(item in old for item in decided) == pictures


def test_a_foreign_sign_stays_readable_on_the_follow_up_turn():
    text = "Mô tả: " + "một con phố đông người vào buổi tối. " * 12 + "\n\n重慶火鍋"
    asked = [{"role": "user", "content": "Biển hiệu ghi gì?"}]
    item = routes.ChatAttachment(name="a.jpg", content=text)
    assert chat_wants_east_asian(asked, [routes.attachment_evidence(item)])
    assert chat_wants_east_asian(asked, [routes.earlier_picture_evidence(item)])
    assert not chat_wants_east_asian(asked, [b"Tool result: x\n" + text.encode()])


def test_a_file_name_read_in_the_picture_is_not_a_made_up_file():
    class Inference:
        async def complete(self, messages, **options):
            raise RuntimeError("asked again")

    service = SimpleNamespace(inference=Inference())
    said = 'Màn hình thông báo đã tải xuống tệp "bao-cao-quy-3.xlsx".'
    result = SimpleNamespace(answer=said, steps=(), observations=())
    asked = [{"role": "user", "content": "Trong ảnh thông báo gì?"}]
    shown = [routes.ChatAttachment(name="a.png", content="Đã tải bao-cao-quy-3.xlsx")]
    args = (service, asked, asked[0]["content"], {}, result)
    assert asyncio.run(routes.answer_without_unmade_file(*args, shown)) is None
    kept = asyncio.run(routes.answer_without_unmade_file(*args))
    assert kept == NO_NEW_FILE_ANSWER


def test_the_turns_own_attachment_replaces_the_earlier_picture():
    own = body(attachments=[{"name": "moi.txt", "content": "mới"}])
    assert routes.earlier_pictures(own) == ()
    assert routes.outside_texts(own) == 1
    assert routes.agent_evidence(own) == [b"Attached file: moi.txt\n\nm\xe1\xbb\x9bi"]


def test_the_request_is_unchanged_without_the_field():
    plain = body(earlier_pictures=[])
    assert routes.earlier_pictures(plain) == ()
    assert routes.agent_evidence(plain) == []
    assert routes.outside_texts(plain) == 0


def test_the_picture_counts_as_outside_text_for_memory():
    turn = MemoryTurn(uuid4(), None, None, routes.outside_texts(body()))
    assert turn.attachments == 1
    assert routes.turn_tainted(
        attachments=turn.attachments, explicit_tool=None, agent_steps=()
    )


@pytest.mark.parametrize(
    "pictures",
    [
        [PICTURE] * 3,
        [{"name": "a.jpg", "content": ""}],
        [{"name": "a.jpg", "content": "x" * 40000}] * 2,
    ],
)
def test_too_many_or_too_large_pictures_are_refused(pictures):
    with pytest.raises(ValidationError):
        body(earlier_pictures=pictures)


@pytest.mark.parametrize("field", ["earlier_pictures", None])
def test_http_the_agent_step_and_the_answer_read_the_picture(
    auth_settings, tmp_path, monkeypatch, caplog, field
):
    client, inference = agent_client(
        tmp_path, monkeypatch, [answer("Không có người.")], documents=False, image=False
    )
    seen = []
    original = inference.action

    async def action(messages, *, catalog=(), **options):
        seen.append(options)
        return await original(messages, catalog=catalog, **options)

    inference.action = action
    caplog.set_level(logging.INFO)
    sent = body().model_dump(mode="json", include={"messages"})
    if field:
        sent[field] = [PICTURE]
    with client:
        reply = client.post(
            PREFIX + "/chat/stream", headers=bearer(auth_settings), json=sent
        )
    assert reply.status_code == 200
    expected = [routes.earlier_picture_evidence(routes.ChatAttachment(**PICTURE))]
    assert seen[0]["attachments"] == (expected if field else [])
    assert (seen[0].get("evidence") or []) == (expected if field else [])
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert SECRET not in text and "nha-rieng-tu" not in text
    assert ("product_earlier_pictures_read" in text) is bool(field)


def test_two_earlier_pictures_say_which_was_attached_first():
    newest, oldest = (routes.ChatAttachment(name=n, content="x") for n in ("b", "a"))
    first, second = (raw.decode() for raw in routes.earlier_evidence((newest, oldest)))
    # The newest still comes first, so a full context drops the oldest.
    assert first.startswith(
        f"{routes.EARLIER_PICTURE}b\nAttached as picture 2 of 2\n\n"
    )
    assert second.startswith(
        f"{routes.EARLIER_PICTURE}a\nAttached as picture 1 of 2\n\n"
    )
    assert routes.earlier_evidence((oldest,)) == [
        routes.earlier_picture_evidence(oldest)
    ]
