"""What a turn with files tells: cut answers, the host's lines, fewer questions (ADR-255)."""

import json
import logging
import re

import httpx
import pytest

from apps.harness import routes
from apps.harness.inference import ProductInference
from test_harness_chat_stream import frames
from test_o3_cut_steps import call, step
from test_o3_loop import core  # noqa: F401
from tests.test_agent_create_tools import agent_client
from tests.test_product_harness import PREFIX, bearer

CONTRACT = "Điều 1. Bên A trả 5.000.000 đồng cho đợt 1.\n" * 5
CUT = "Điều 1 nói rằng bên A trả tiền. " * 10


def filled(schema, wanted):
    """An answer to a closed question: the ``wanted`` fields, else the plainest value."""
    if "enum" in schema:
        plain = [x for x in ("none", "people") if x in schema["enum"]]
        return (plain or schema["enum"])[0]
    kind = schema.get("type")
    if kind == "object":
        return {
            key: wanted.get(key, filled(value, wanted))
            for key, value in schema["properties"].items()
        }
    plain = {"boolean": False, "array": [], "string": ""}
    return plain.get(kind, schema.get("minimum", 0))


@pytest.fixture
def ask(core, auth_settings, tmp_path, monkeypatch):  # noqa: F811
    """Send one message over the real routes; (reply, how often each kind of request came)."""

    def send(path, body, *replies, answer="Xong.", file=None, wanted=None, seen=None):
        core["replies"] += replies
        asked = []

        async def handler(request):
            if not request.url.path.endswith("/chat/completions"):
                return httpx.Response(404)
            sent = json.loads(request.content)
            if form := sent.get("response_format"):
                schema = form.get("schema") or form["json_schema"]["schema"]
                asked.append(sent["messages"][-1]["content"])
                text = json.dumps(filled(schema, wanted or {}))
                item = {"finish_reason": "stop", "message": {"content": text}}
                return httpx.Response(200, json={"choices": [item]})
            asked.append("STREAM" if sent.get("stream") else "STEP")
            if seen is not None:
                seen.append(json.dumps(sent["messages"], ensure_ascii=False))
            if sent.get("stream"):
                rows = [
                    {"choices": [{"delta": {"content": answer}}]},
                    {"choices": [{"delta": {}, "finish_reason": "stop"}]},
                ]
                text = "".join(f"data: {json.dumps(row)}\n\n" for row in rows)
                return httpx.Response(200, text=text + "data: [DONE]\n\n")
            plain = {"finish_reason": "stop", "message": {"content": answer}}
            item = core["replies"].pop(0) if core["replies"] else plain
            return httpx.Response(200, json={"choices": [item]})

        inference = ProductInference(transport=httpx.MockTransport(handler))
        client, _ = agent_client(tmp_path, monkeypatch, [])
        with client:
            client.app.state.product_harness.inference = inference
            if file is not None:
                headers = {
                    **bearer(auth_settings),
                    "Content-Type": "application/octet-stream",
                    "X-Aevra-Filename": "hop-dong.txt",
                }
                kept = client.post(
                    PREFIX + "/attachments/extract",
                    content=file.encode(),
                    headers=headers,
                ).json()
                body = body({"name": "hop-dong.txt", "file_id": kept["file_id"]}, kept)
            reply = client.post(
                PREFIX + path,
                headers=bearer(auth_settings),
                json={"preset": "fast", "stream": path.endswith("stream"), **body},
            )
        assert reply.status_code == 200, reply.text
        return reply, asked

    return send


def text_of(reply, path):
    if path == "/chat":
        return routes.completion_text(reply.json()["result"])
    return routes.stream_delta_text(reply.content)


def with_attached(question):
    def body(item, kept):
        attached = {**item, "content": kept["content"]}
        return {
            "messages": [{"role": "user", "content": question}],
            "attachments": [attached],
        }

    return body


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_a_cut_answer_about_an_attached_file_is_shown(ask, path):
    cut = {"finish_reason": "length", "message": {"content": CUT}}
    body = with_attached("Giải thích thật chi tiết từng điều của hợp đồng này")
    reply, _ = ask(path, body, cut, file=CONTRACT)
    assert text_of(reply, path).startswith(CUT.strip())
    if path == "/chat/stream":
        (told,) = [data for kind, data in frames(reply.text) if kind == "error"]
        assert "incomplete_completion" in told
        assert reply.text.index("bên A") < reply.text.index("incomplete_completion")


@pytest.mark.asyncio
async def test_a_cut_answer_is_checked_before_it_is_shown(monkeypatch):
    async def stream():
        yield routes.chat_tools.sse({"choices": [{"delta": {"content": "Nửa câu"}}]})
        raise routes.IncompleteCompletion("INCOMPLETE")

    def guarded(agent, text, facts):
        return type("Decision", (), {"text": f"đã soát: {text}"})

    monkeypatch.setattr(routes, "guarded_answer", guarded)
    shown = []
    with pytest.raises(routes.IncompleteCompletion):
        async for frame in routes.buffered_answer_frames(stream(), None, None):
            shown.append(routes.stream_delta_text(frame))
    assert shown == ["đã soát: Nửa câu"]


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_a_failed_search_is_told_with_a_file_too(ask, monkeypatch, path):
    search = step(call("web.search", json.dumps({"query": "giá thép hôm nay"})))
    markup = {
        "finish_reason": "stop",
        "message": {"content": '<tool_call>{"name": "x"}</tool_call>'},
    }

    async def answered(service, body, turn):
        item = {"message": {"content": "Giá trong hợp đồng cao hơn."}}
        return {"choices": [{"finish_reason": "stop", **item}]}, {}

    monkeypatch.setattr(routes, "completed_or_cut", answered)
    body = with_attached(
        "Tìm trên web giá thép hôm nay rồi so với giá trong hợp đồng này"
    )
    reply, asked = ask(
        path,
        body,
        search,
        markup,
        answer="Giá trong hợp đồng cao hơn.",
        file=CONTRACT,
    )
    text = text_of(reply, path)
    assert text.startswith("Giá trong hợp đồng cao hơn.")
    assert text.count("tìm trên web không thành công") == 1
    assert ("STREAM" in asked) is (path == "/chat/stream")


def test_when_every_step_failed_an_answer_from_a_file_is_not_called_a_guess(ask):
    failing = [
        step(call("calc", json.dumps({"expression": f"1/0+{n}"}))) for n in range(2)
    ]
    failing += [failing[-1], failing[-1]]
    seen = []
    said = "Theo hợp đồng, tổng là 25.000.000 đồng."
    body = with_attached("Tính giúp tổng tiền phải trả trong hợp đồng này")
    reply, _ = ask(
        "/chat/stream", body, *failing, answer=said, file=CONTRACT, seen=seen
    )
    text = text_of(reply, "/chat/stream")
    assert text.startswith(said) and "công cụ gọi trong lượt này đều lỗi" in text
    assert "tệp đã có trong hội thoại" in text
    last = seen[-1]
    assert "Every step of this turn failed" in last
    assert "from the files and texts already in this conversation" in last


OLD = {"at": 1, "user": "Kho thuê bao nhiêu?", "assistant": "Kho 9 triệu."}


def context_frames(reply):
    return [data for kind, data in frames(reply.text) if kind == "context"]


def test_old_pairs_of_this_chat_send_no_empty_context_frame(ask):
    """The page keeps the last context it got: {} would hide the real numbers."""
    body = {
        "messages": [{"role": "user", "content": "Kho đó rộng bao nhiêu mét?"}],
        "earlier_turns": [OLD],
        "earlier_files": [{"name": "kho.txt", "content": "Kho ở Quận 7."}],
    }
    seen = []
    reply, _ = ask("/chat/stream", body, seen=seen)
    assert "Kho 9 triệu." in seen[0]
    assert context_frames(reply) == []


@pytest.mark.parametrize("need", ["none", "whole"])
def test_a_message_that_needs_no_file_is_not_asked_about_files_twice(ask, need):
    long = "".join(f"Khoản {n}. Bên A trả đợt {n}.\n" for n in range(3000))

    def body(item, kept):
        start = kept["content"][:20000]
        return {
            "messages": [
                {"role": "user", "content": "Tóm tắt hợp đồng này"},
                {"role": "assistant", "content": "Hợp đồng chia nhiều đợt."},
                {"role": "user", "content": "Cách pha cà phê muối tại nhà thế nào?"},
            ],
            "earlier_files": [{**item, "content": start, "cut": True}],
            "conversation_file_ids": [item["file_id"]],
        }

    reply, asked = ask("/chat/stream", body, file=long, wanted={"need": need})
    judged = [text for text in asked if re.search(r"start_is_enough", text)]
    assert bool(judged) is (need != "none")
    assert text_of(reply, "/chat/stream").startswith("Xong.")


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_one_line_tells_how_long_the_first_words_took(ask, caplog, path):
    caplog.set_level(logging.INFO)
    question = "Mức phạt vượt đèn đỏ là bao nhiêu?"
    _, asked = ask(path, {"messages": [{"role": "user", "content": question}]})
    before = asked.index("STEP")
    (line,) = [m for m in caplog.messages if m.startswith("product_turn_timing")]
    told = dict(part.split("=") for part in line.split()[1:])
    assert told["route"] == path.rsplit("/", 1)[-1]
    assert before >= 1 and int(told["questions"]) == before
    first, text, total = (
        float(told[f"{key}_seconds"]) for key in ("first_step", "first_text", "total")
    )
    assert 0 <= first <= text <= total
    assert question not in line


def test_a_turn_without_an_answer_has_no_time_for_its_first_words(caplog):
    from apps.harness.turn_clock import TurnClock

    caplog.set_level(logging.INFO)
    TurnClock().log("o", "stream")
    assert "first_step_seconds=- first_text_seconds=-" in caplog.messages[-1]
