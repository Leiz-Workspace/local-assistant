"""An answer that the route writes after the loop says why the turn stopped (goes with routes.patch)."""

import json

import pytest

import apps.harness.routes as routes
from src.application.services.agent_loop import AgentLoop
from test_full_window import call, core, post, step, window  # noqa: F401


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_an_answer_written_after_the_loop_gets_the_hosts_lines(
    window,  # noqa: F811
    auth_settings,
    tmp_path,
    monkeypatch,
    path,  # noqa: F811
):
    begin = AgentLoop.__init__

    def one_step(self, *args, **options):
        begin(self, *args, **{**options, "max_steps": 1})

    async def nothing(self, *args, **options):
        return None

    monkeypatch.setattr(AgentLoop, "__init__", one_step)
    monkeypatch.setattr(AgentLoop, "last_answer", nothing)
    window["replies"] += [
        step(call("calc", json.dumps({"expression": "1+1"}))),
        {"finish_reason": "stop", "message": {"content": "Trả lời."}},
    ]

    async def answered(service, body, turn):
        return {"choices": [window["replies"].pop(0)]}, {}

    monkeypatch.setattr(routes, "completed_or_cut", answered)
    reply = post(window, tmp_path, monkeypatch, auth_settings, path, 100)
    if path == "/chat":
        text = routes.completion_text(reply.json()["result"])
    else:
        text = routes.stream_delta_text(reply.content)
    assert text.startswith("Trả lời.") and text.count("đã dùng hết số bước") == 1
