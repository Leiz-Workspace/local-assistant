"""A second look at an attached picture for a detail its text does not hold (ADR-201 §2.3)."""

import asyncio
import json
import logging
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import chat_tools, picture_look, routes
from src.application.services.plan_script import chat_wants_east_asian
from src.infrastructure.artifact_store import ArtifactStore, ArtifactStoreError
from tests.test_agent_create_tools import agent_client, answer
from tests.test_product_harness import PREFIX, bearer

SECRET = "MEO-TRANG-BEN-CUA-SO"
ASK = "Mắt con mèo màu gì?"
SEEN = "Mắt mèo màu vàng lục."


def item(name="meo.jpg", content=SECRET, kept=True):
    """One attached picture as the browser sends it."""
    return routes.ChatAttachment(
        name=name, content=content, file_id=uuid4() if kept else None
    )


class Asked:
    """Inference whose closed question gets one scripted reply."""

    transport = None

    def __init__(self, reply):
        self.reply, self.calls = reply, []

    async def plan(self, messages, *, schema, evidence=(), **options):
        self.calls.append((messages, schema, evidence))
        if isinstance(self.reply, BaseException):
            raise self.reply
        return self.reply, {}


def reply(pictures, question=ASK, kind=picture_look.ABOUT, stated=""):
    return json.dumps(
        {"kind": kind, "pictures": pictures, "question": question, "stated": stated},
        ensure_ascii=False,
    )


def decide(asked, items, request=ASK):
    messages = [
        {"role": "assistant", "content": "Đây là con mèo."},
        {"role": "user", "content": request},
    ]
    return asyncio.run(
        picture_look.pictures_to_look_at(asked, items, messages, request)
    )


def test_the_model_names_the_picture_and_the_question():
    items = [item("a.pdf"), item("b.jpg", "B"), item("c.webp", "C")]
    asked = Asked(reply([2], " Mắt con mèo\nmàu gì? "))
    assert decide(asked, items) == ((2,), ASK)
    ((messages, schema, evidence),) = asked.calls
    assert schema["properties"]["pictures"]["items"]["enum"] == [1, 2]
    assert evidence == (b"Picture 1: b.jpg\n\nB", b"Picture 2: c.webp\n\nC")
    assert "Đây là con mèo." in messages[0]["content"]
    assert f'"user_request": "{ASK}"' in messages[0]["content"]


@pytest.mark.parametrize(
    "answer_text",
    [
        reply([1], ""),
        reply([1], "  "),
        reply([1], kind="other"),
        reply([1], kind="make_or_change"),
        reply([1], kind="written_text"),
        reply([1], stated=SECRET),
        reply([1], stated=f" {SECRET.lower()}. "),
        reply([2]),
        reply([0]),
        reply([True]),
        reply(["1"]),
        "{}",
        "[]",
        "not json",
        RuntimeError(SECRET),
        TimeoutError(),
    ],
)
def test_no_look_or_a_failed_decision_changes_nothing(answer_text, caplog):
    caplog.set_level(logging.INFO)
    assert decide(Asked(answer_text), [item()])[0] == ()
    assert SECRET not in caplog.text and "meo.jpg" not in caplog.text


@pytest.mark.parametrize(
    "items", [[], [item(kept=False)], [item("bao-cao.docx")], [item("khong-duoi")]]
)
def test_nothing_is_asked_without_a_kept_picture(items):
    asked = Asked(reply([1]))
    assert decide(asked, items) == ((), "")
    assert asked.calls == []


@pytest.mark.parametrize("stated", ["", "...", "mắt màu xanh", "meo-trang-ben-cua"])
def test_a_quote_the_text_does_not_hold_is_not_believed(stated):
    # The last quote ends inside a word of the text, so it is not a quote of it.
    text = "MEO-TRANG-BEN-CUASO"
    asked = Asked(reply([1], stated=stated))
    assert decide(asked, [item(content=text)]) == ((0,), ASK)


def test_a_quote_from_another_picture_does_not_answer_for_the_one_asked_about():
    items = [item("a.jpg", "bánh xe màu đen"), item("b.jpg", "một chiếc ghế")]
    asked = Asked(reply([2], stated="Bánh xe màu đen"))
    assert decide(asked, items) == ((1,), ASK)


def test_a_quote_answers_only_for_the_picture_that_holds_it():
    items = [
        item("a.jpg", "Xe đỏ, bánh xe màu đen."),
        item("b.jpg", "Một chiếc xe xanh."),
    ]
    asked = Asked(reply([1, 2], stated="bánh xe màu đen"))
    assert decide(asked, items) == ((1,), ASK)


def test_a_question_that_names_no_picture_is_about_the_first_ones():
    items = [item(f"{name}.jpg", name) for name in "abc"]
    assert decide(Asked(reply([])), items) == ((0, 1), ASK)
    assert decide(Asked(reply([3])), items) == ((2,), ASK)


def test_earlier_pictures_are_numbered_in_the_order_they_were_attached():
    # The browser sends earlier pictures newest first.
    items = [item("second.jpg", "B"), item("first.jpg", "A")]
    asked = Asked(reply([1]))
    chosen, _ = asyncio.run(
        picture_look.pictures_to_look_at(asked, items, [], ASK, newest_first=True)
    )
    assert chosen == (1,)
    assert asked.calls[0][2] == (
        b"Picture 1: first.jpg\n\nA",
        b"Picture 2: second.jpg\n\nB",
    )


def test_a_picture_seen_again_keeps_its_place_beside_many_tool_results():
    seen = item(content=f"A\n\n{picture_look.LOOK_LABEL}\nHỏi: {ASK}\nThấy: {SEEN}")
    looked, other = (
        routes.earlier_picture_evidence(value) for value in (seen, item("b.jpg", "B"))
    )
    rows = [
        SimpleNamespace(
            tool="calc", state="completed", code=None, text=str(n), artifacts=()
        )
        for n in range(5)
    ]
    agent = SimpleNamespace(steps=5, observations=rows)
    turn = {"evidence": [other, looked]}
    evidence = routes.agent_answer_options(turn, agent)["evidence"]
    assert len(evidence) == routes.RESULT_SLOTS
    assert evidence[1] == looked and other not in evidence


def test_a_cancelled_decision_stops_the_turn():
    with pytest.raises(asyncio.CancelledError):
        decide(Asked(asyncio.CancelledError()), [item()])


def test_a_long_text_is_shortened_for_the_decision_only():
    asked = Asked(reply([1]))
    decide(asked, [item(content="ạ" * 20000)])
    shown = asked.calls[0][2][0].decode()
    assert len(shown) < 6100 and shown.endswith("[...]")


def second_look(monkeypatch, items, chosen, answers, limit=64000):
    replies = iter(answers)

    async def look(store, owner, picture, question, profile, *, transport=None):
        value = next(replies)
        if isinstance(value, BaseException):
            raise value
        return value

    monkeypatch.setattr(picture_look, "look", look)
    return asyncio.run(
        picture_look.looked_at(None, uuid4(), items, chosen, ASK, "core", limit)
    )


def test_what_was_seen_joins_the_text_of_that_picture_only(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    items = [item("a.jpg", "A"), item("b.jpg", "B")]
    first, second = second_look(monkeypatch, items, (1,), [SEEN])
    assert first is items[0]
    assert second.content == f"B\n\n{picture_look.LOOK_LABEL}\nHỏi: {ASK}\nThấy: {SEEN}"
    assert (second.name, second.file_id) == ("b.jpg", items[1].file_id)
    assert items[1].content == "B"
    assert SEEN not in caplog.text and ASK not in caplog.text


def test_a_slip_in_what_was_seen_does_not_open_the_script_guard(monkeypatch):
    slip = "Con mèo nằm trên 沙发 màu xám."
    (seen,) = second_look(monkeypatch, [item()], (0,), [slip])
    asked = [{"role": "user", "content": "Con mèo nằm ở đâu?"}]
    for encode in (routes.attachment_evidence, routes.earlier_picture_evidence):
        assert slip in encode(seen).decode()
        assert not chat_wants_east_asian(asked, [encode(seen)])
    sign = seen.model_copy(update={"content": f"重慶火鍋\n\n{seen.content}"})
    assert chat_wants_east_asian(asked, [routes.attachment_evidence(sign)])


def test_a_failed_look_keeps_the_others(monkeypatch, caplog):
    items = [item("a.jpg", "A"), item("b.jpg", "B")]
    answers = [ArtifactStoreError("file_not_found", 404), SEEN]
    first, second = second_look(monkeypatch, items, (0, 1), answers)
    assert first is items[0] and SEEN in second.content
    assert "file_not_found" in caplog.text


def test_an_answer_that_does_not_fit_is_left_out(monkeypatch):
    items = [item("a.jpg", "A" * 100)]
    assert second_look(monkeypatch, items, (0,), [SEEN], limit=150) == items


def test_a_cancelled_look_stops_the_turn(monkeypatch):
    with pytest.raises(asyncio.CancelledError):
        second_look(monkeypatch, [item()], (0,), [asyncio.CancelledError()])


def test_the_kept_original_is_read_with_the_question(monkeypatch, tmp_path):
    owner, sent = uuid4(), []
    root = tmp_path / "store"
    root.mkdir(mode=0o700)
    store = ArtifactStore(root)
    row = store.put(owner, b"RAW", name="meo.jpg", kind="files", source="upload")
    picture = routes.ChatAttachment(name="meo.jpg", content="A", file_id=row["id"])

    def prepare(source, suffix, number, mode, limit):
        assert (source.read(), suffix, number, mode) == (b"RAW", "jpg", 1, "vlm")
        return {"image_base64": "UE5H", "width": 10, "height": 20}

    class Adapter:
        def __init__(self, **options):
            sent.append(options["transport"])

        async def complete_image(self, *, image, question):
            sent.append((image.png, image.width, image.height, question))
            return SimpleNamespace(
                content=json.dumps({"answer": f" {SEEN}\n", "uncertainties": []})
            )

    monkeypatch.setattr(picture_look, "prepare_page", prepare)
    monkeypatch.setattr(picture_look, "CoreVisionChatAdapter", Adapter)
    look = picture_look.look(store, owner, picture, ASK, "core", transport="T")
    assert asyncio.run(look) == SEEN
    assert sent == ["T", (b"PNG", 10, 20, picture_look.LOOK + ASK)]
    with pytest.raises(ArtifactStoreError):
        asyncio.run(picture_look.look(store, uuid4(), picture, ASK, "core"))


def test_the_longest_question_fits_the_vision_request():
    longest = picture_look.LOOK + "ộ" * picture_look.QUESTION_CHARS
    assert len(longest.encode()) <= 2048


def chat_body(latest=ASK, field="earlier_pictures", **fields):
    return routes.ChatInput(
        messages=[{"role": "user", "content": latest}], **{field: [item()]}, **fields
    )


def gate(body, *, profile="core", store=object(), call=None):
    asked = Asked(reply([1]))
    service = SimpleNamespace(profile=profile, inference=asked)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(artifact_store=store))
    )
    wanted = asyncio.run(routes.pictures_to_look_at(body, service, request, call))
    return wanted, len(asked.calls)


@pytest.mark.parametrize("field", ["earlier_pictures", "attachments"])
def test_a_turn_with_a_picture_is_decided_once(field):
    assert gate(chat_body(field=field)) == (((0,), ASK), 1)


@pytest.mark.parametrize(
    "options",
    [{"profile": "agent"}, {"store": None}, {"call": object()}],
)
def test_the_decision_is_skipped_where_no_look_is_possible(options):
    assert gate(chat_body(), **options) == (None, 0)


@pytest.mark.parametrize(
    "latest, field",
    [
        ("Cảm ơn bạn", "earlier_pictures"),
        ("Cảm ơn bạn", "attachments"),
        ("/image một con mèo", "earlier_pictures"),
    ],
)
def test_thanks_and_a_new_image_ask_nothing(latest, field):
    assert gate(chat_body(latest, field)) == (None, 0)


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
@pytest.mark.parametrize("field", ["earlier_pictures", "attachments"])
def test_the_answer_reads_what_the_second_look_saw(
    path, field, tmp_path, monkeypatch, auth_settings
):
    async def look(*args, **options):
        return SEEN

    monkeypatch.setattr(picture_look, "look", look)

    async def unchecked(*args):
        """Without the questions about orders in the files (test_attached_orders)."""
        return None

    monkeypatch.setattr(routes, "settle_orders", unchecked)
    client, inference = agent_client(tmp_path, monkeypatch, [answer("Màu vàng lục.")])
    steps, original = [], inference.agent_call

    async def agent_call(messages, **options):
        steps.append(options)
        return await original(messages, **options)

    inference.agent_call = agent_call
    asked = Asked(reply([1]))
    inference.plan = asked.plan
    sent = {
        "messages": [{"role": "user", "content": ASK}],
        field: [item().model_dump(mode="json")],
    }
    with client:
        response = client.post(PREFIX + path, headers=bearer(auth_settings), json=sent)
    assert response.status_code == 200, response.text
    assert len(asked.calls) == 1
    for evidence in (steps[0]["attachments"], steps[0]["evidence"]):
        (raw,) = evidence
        assert SECRET.encode() in raw and SEEN.encode() in raw
    assert steps[0]["instructions"].endswith(picture_look.RULE)
    shown, cleared = (chat_tools.looking_frame(done).decode() for done in (False, True))
    assert (shown + cleared in response.text) == (path == "/chat/stream")


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_a_failed_look_leaves_the_turn_without_the_rule(
    path, tmp_path, monkeypatch, auth_settings
):
    async def look(*args, **options):
        raise ArtifactStoreError("file_not_found", 404)

    monkeypatch.setattr(picture_look, "look", look)
    client, inference = agent_client(tmp_path, monkeypatch, [answer("Không rõ.")])
    steps, original = [], inference.agent_call

    async def agent_call(messages, **options):
        steps.append(options)
        return await original(messages, **options)

    inference.agent_call = agent_call
    inference.plan = Asked(reply([1])).plan
    sent = {
        "messages": [{"role": "user", "content": ASK}],
        "attachments": [item().model_dump(mode="json")],
    }
    with client:
        response = client.post(PREFIX + path, headers=bearer(auth_settings), json=sent)
    assert response.status_code == 200, response.text
    assert picture_look.RULE not in (steps[0].get("instructions") or "")
    assert picture_look.LOOK_LABEL.encode() not in steps[0]["evidence"][0]
    cleared = chat_tools.looking_frame(done=True).decode()
    assert (cleared in response.text) == (path == "/chat/stream")


def test_the_rule_follows_the_owners_instructions():
    turn = {"preset": "balanced", "instructions": "OWNER"}
    assert picture_look.with_rule(turn)["instructions"] == "OWNER" + picture_look.RULE
    assert picture_look.with_rule({})["instructions"] == picture_look.RULE
    assert turn["instructions"] == "OWNER"


# --- pictures of earlier messages among the files (ADR-256) --------------------------------------


def old(name, content="", **more):
    """A picture of an earlier message as the browser sends it with the files."""
    return dict(name=name, content=content, file_id=str(uuid4()), **more)


def looks(body, monkeypatch, pictures=(1,)):
    """(the pictures CORE could choose from, the body with what the look saw)."""

    async def look(store, owner, item, *args, **options):
        """Say which picture was seen."""
        return f"Đã nhìn {item.name}."

    monkeypatch.setattr(picture_look, "look", look)
    asked = Asked(reply(list(pictures)))
    service = SimpleNamespace(profile="core", inference=asked)
    state = SimpleNamespace(artifact_store=object())
    request = SimpleNamespace(app=SimpleNamespace(state=state))

    async def turn():
        """Both halves, as the routes call them."""
        wanted = await routes.pictures_to_look_at(body, service, request, None)
        return await routes.with_looked_at(body, uuid4(), service, request, wanted)

    seen = asyncio.run(turn())
    shown = [raw.decode().split("\n")[0] for raw in asked.calls[0][2]]
    return shown, seen


def test_a_picture_that_travels_with_the_earlier_files_is_seen_again(monkeypatch):
    """Newest first as sent; Picture 1 is the oldest, and a named one keeps its place."""
    rows = [old(f"{n}.jpg") for n in "fedcb"] + [dict(name="x.txt", content="chữ")]
    body = chat_body("Trong a.jpg con mèo màu gì?")
    body.earlier_files = [routes.EarlierFile(**row) for row in [*rows, old("a.jpg")]]
    shown, seen = looks(body, monkeypatch)
    assert shown == [
        f"Picture {n}: {name}"
        for n, name in enumerate(["a.jpg", "e.jpg", "f.jpg", "meo.jpg"], 1)
    ]
    assert "Đã nhìn a.jpg." in seen.earlier_files[-1].content
    assert body.earlier_files[-1].content == ""
    (block,) = routes.earlier_files_evidence(seen)
    text = block.decode()
    assert "Đã nhìn a.jpg." in text and routes.PICTURE_UNTOLD in text
    # Pictures are no documents of which something was left unread.
    assert "is not shown" not in text.partition("[File 1]")[2]
    assert routes.unread_earlier(seen, ["none"] * 7) == [{"index": 5, "shown": "none"}]


def test_old_pictures_stand_beside_a_new_attachment(monkeypatch):
    """ "So với ảnh trước": the new one stays Picture 1 and the others say when they came."""
    body = chat_body("So với ảnh trước thì mèo nào đậm hơn?", field="attachments")
    body.earlier_files = [routes.EarlierFile(**old("cu.jpg", "một con mèo"))]
    shown, seen = looks(body, monkeypatch, pictures=(1, 2))
    assert shown == [
        "Picture 1: meo.jpg",
        "Picture 2: (sent in an earlier message) cu.jpg",
    ]
    assert "Đã nhìn meo.jpg." in seen.attachments[0].content
    assert seen.earlier_files[0].name == "cu.jpg"
    assert seen.earlier_files[0].content.startswith("một con mèo")
    assert "Đã nhìn cu.jpg." in seen.earlier_files[0].content
