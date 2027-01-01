"""An answer that reached its output limit comes back on /chat with its text, and the CLI says so."""

import httpx
import pytest

from apps.harness.inference import IncompleteCompletion
from tests.test_agent_create_tools import agent_client, answer, call, hand_over
from tests.test_cli_assets_tools import chat_server, run  # noqa: F401
from tests.test_harness_artifacts import PREFIX, bearer
from tests.test_stray_script import text_of

HALF = "Bước một là đun nước, bước hai là"


def cut(partial, capped=False):
    """What the inference raises for an answer that stopped at its limit."""
    return IncompleteCompletion("INCOMPLETE", partial, capped)


def ask(
    tmp_path,
    monkeypatch,
    auth_settings,
    steps,
    preset,
    complete=None,
    path="/chat",
    text="Cách pha trà?",
):
    """One turn; the response."""
    client, inference = agent_client(tmp_path, monkeypatch, [])

    async def agent_call(messages, **options):
        """The next step, or its fault."""
        step = steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step

    async def answered(messages, **options):
        """The answer request fails as scripted."""
        raise complete

    inference.agent_call = agent_call
    if complete is not None:
        inference.complete = answered
    body = {"messages": [{"role": "user", "content": text}], "preset": preset}
    with client:
        reply = client.post(PREFIX + path, headers=bearer(auth_settings), json=body)
        assert not client.app.state.product_harness.admission.in_use()
    return reply


@pytest.mark.parametrize(
    ("steps", "preset", "complete"),
    [
        ([hand_over()], "balanced", cut(HALF)),
        # The step had the whole limit of the level: nothing is written a second time.
        ([cut(HALF, capped=True)], "fast", None),
    ],
)
def test_a_cut_answer_keeps_its_text(
    steps, preset, complete, tmp_path, monkeypatch, auth_settings
):
    reply = ask(tmp_path, monkeypatch, auth_settings, steps, preset, complete)
    assert reply.status_code == 200, reply.text
    (choice,) = reply.json()["result"]["choices"]
    assert choice["message"]["content"] == HALF
    assert choice["finish_reason"] == "length"
    assert reply.json()["code"] == "incomplete_completion"


@pytest.mark.parametrize("partial", [None, " \n"])
def test_an_answer_without_a_word_is_an_error(
    partial, tmp_path, monkeypatch, auth_settings
):
    reply = ask(
        tmp_path, monkeypatch, auth_settings, [hand_over()], "balanced", cut(partial)
    )
    assert reply.status_code == 502


def test_a_whole_answer_has_no_code(tmp_path, monkeypatch, auth_settings):
    reply = ask(tmp_path, monkeypatch, auth_settings, [answer("Đây ạ.")], "fast")
    assert reply.status_code == 200 and "code" not in reply.json()


def test_the_cli_prints_the_text_and_how_to_go_on(run, monkeypatch):  # noqa: F811
    """Only a conversation can go on; one message just says that the answer was cut."""
    choice = dict(message=dict(content=HALF), finish_reason="length")
    reply = dict(
        result=dict(choices=[choice]), context={}, code="incomplete_completion"
    )
    typed = iter(["Cách pha trà?", "/exit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(typed))
    code, out, err = run(chat_server(reply), "chat")
    assert code == 0 and HALF in out
    assert 'Câu trả lời bị cắt; gõ "viết tiếp"' in err
    code, out, err = run(chat_server(reply), "chat", "--message", "Cách pha trà?")
    assert code == 0 and HALF in out
    assert "Câu trả lời bị cắt." in err and "viết tiếp" not in err


def test_a_cut_stream_shows_what_a_filter_still_held(
    tmp_path, monkeypatch, auth_settings
):
    """An open bracket may begin the id of a file, so its text waits (answer_denials)."""
    text = "Giá trị cần nhớ là danh sách sau: [12, 15, 18, 21, 24"
    reply = ask(
        tmp_path,
        monkeypatch,
        auth_settings,
        [cut(text, capped=True)],
        "fast",
        path="/chat/stream",
    )
    assert text_of(frame + b"\n\n" for frame in reply.content.split(b"\n\n")) == text
    assert reply.text.rstrip().rpartition("event: error")[2].count("incomplete_")
    assert "[DONE]" not in reply.text


NO_ROOM = httpx.PoolTimeout("core_room")
SUM = "Tính 12*12 rồi giải thích."


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_a_step_without_room_in_core_leaves_an_answer_from_the_steps_before(
    path, tmp_path, monkeypatch, auth_settings
):
    steps = [call("calc", {"expression": "12*12"}), NO_ROOM]
    reply = ask(
        tmp_path, monkeypatch, auth_settings, steps, "balanced", path=path, text=SUM
    )
    assert reply.status_code == 200, reply.text
    assert "inference_busy" not in reply.text and not steps
    if path == "/chat":
        body = reply.json()
        assert [step["tool"] for step in body["agent_steps"]] == ["calc"]
        assert body["context"]["agent_decision"] == "incomplete"
        assert body["result"]["choices"][0]["message"]["content"]
    else:
        assert "data: [DONE]" in reply.text


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
@pytest.mark.parametrize("before", [[], [call("no.such_tool", {})]])
def test_a_turn_that_did_nothing_yet_says_that_core_is_busy(
    before, path, tmp_path, monkeypatch, auth_settings
):
    reply = ask(
        tmp_path,
        monkeypatch,
        auth_settings,
        [*before, NO_ROOM],
        "balanced",
        path=path,
        text=SUM,
    )
    assert reply.status_code == (503 if path == "/chat" else 200)
    assert "inference_busy" in reply.text and "[DONE]" not in reply.text


def test_an_answer_without_room_in_core_says_that_it_is_busy(
    tmp_path, monkeypatch, auth_settings
):
    reply = ask(
        tmp_path, monkeypatch, auth_settings, [hand_over()], "balanced", NO_ROOM
    )
    assert reply.status_code == 503 and "inference_busy" in reply.text
