"""code.run app wiring (ADR-209 §7.7, E15): opt-in lifecycle, status, outer bound and offering."""

import asyncio
from types import SimpleNamespace

import pytest

from apps.harness import main as harness_main
from apps.harness import routes
from apps.harness.routes import agent_seconds, code_capability, data_attachments
from src.application.services.tool_registry import CODE_RUN_SECONDS
from src.infrastructure.code_sandbox import CodePolicy
from tests.test_agent_create_tools import agent_client, answer
from tests.test_product_harness import PREFIX, bearer

STD_PROMPT = "Chạy code Python tính độ lệch chuẩn của 1, 2, 3, 4"


def app_with(runner):
    return SimpleNamespace(state=SimpleNamespace(code_runner=runner))


def stub(ready, reason="ready"):
    return SimpleNamespace(ready=ready, reason=reason, policy=CodePolicy())


def test_capability_reports_disabled_without_a_runner():
    report = code_capability(app_with(None))
    assert report == {
        "enabled": False,
        "ready": False,
        "reason": "disabled",
        "limits": {
            "wall_seconds": 30,
            "cpu_seconds": 20,
            "memory_bytes": 2147483648,
            "max_files": 4,
            "max_file_bytes": 20971520,
        },
    }
    assert code_capability(SimpleNamespace())["enabled"] is False


@pytest.mark.parametrize(
    ("runner", "ready", "reason"),
    [
        (stub(True), True, "ready"),
        (stub(False, "venv_stale"), False, "venv_stale"),
        (stub("yes"), False, "ready"),
    ],
    ids=["ready", "stale", "truthy-not-bool"],
)
def test_capability_reports_the_runner(runner, ready, reason):
    report = code_capability(app_with(runner))
    assert (report["enabled"], report["ready"], report["reason"]) == (
        True,
        ready,
        reason,
    )


def test_outer_bound_adds_the_code_allowance_only_when_ready(monkeypatch):
    monkeypatch.setattr(routes, "creation_seconds", lambda *args: 0)

    def service(runner):
        return SimpleNamespace(chat_tools=SimpleNamespace(app=app_with(runner)))

    base = agent_seconds(SimpleNamespace(chat_tools=None))
    assert agent_seconds(service(None)) == base
    assert agent_seconds(service(stub(False))) == base
    assert agent_seconds(service(stub(True))) == base + CODE_RUN_SECONDS


def test_data_attachments_count_kept_and_inline_data_files():
    def item(name, file_id="f", content="a,b\n1,2\n"):
        return SimpleNamespace(name=name, file_id=file_id, content=content)

    kept = "00000000-0000-0000-0000-00000000000{}".format
    body = SimpleNamespace(
        attachments=[
            item("a.CSV", kept(1)),
            item("b.xlsx", kept(2)),
            item("d.txt", kept(3)),
            item("f.pdf", kept(4)),
            item("noext", kept(5)),
            item("g.csv", None),
            item("h.xlsx", None),
            item("i.txt", None),
            item("j.json", "not-a-uuid"),
        ]
    )
    # Kept csv and xlsx, plus the inline csv; a prose .txt, a pdf, an inline xlsx (binary
    # files are only ever kept) and a malformed id are not inputs. The cap is four inputs.
    assert data_attachments(body) == 3
    assert data_attachments(SimpleNamespace()) == 0


@pytest.mark.parametrize(
    "value",
    ["", "0", "true", "yes", " 1", "1 "],
    ids=["empty", "0", "true", "yes", "lead", "trail"],
)
def test_only_the_exact_flag_enables_the_runner(monkeypatch, value):
    monkeypatch.setenv(harness_main.CODE_RUN_ENV, value)
    assert harness_main.start_code_runner() == (None, None)


def test_lifespan_builds_probes_and_closes_the_runner(
    auth_settings, tmp_path, monkeypatch
):
    monkeypatch.setenv(harness_main.CODE_RUN_ENV, "1")
    monkeypatch.setenv(harness_main.CODE_VENV_ENV, str(tmp_path / "absent-venv"))
    client, _ = agent_client(
        tmp_path, monkeypatch, [answer("Xong.")], documents=False, image=False
    )
    with client:
        runner = client.app.state.code_runner
        assert runner is not None
        for _ in range(200):
            if runner.reason != "probe_pending":
                break
            asyncio.run(asyncio.sleep(0.01))
        assert (runner.ready, runner.reason) == (False, "venv_missing")
        status = client.get(PREFIX + "/status", headers=bearer(auth_settings)).json()
        assert status["code_run"]["enabled"] is True
        assert status["code_run"]["reason"] == "venv_missing"
    assert client.app.state.code_runner is None
    assert runner.closed is True


def test_runner_is_off_by_default(auth_settings, tmp_path, monkeypatch):
    monkeypatch.delenv(harness_main.CODE_RUN_ENV, raising=False)
    client, _ = agent_client(
        tmp_path, monkeypatch, [answer("Xong.")], documents=False, image=False
    )
    with client:
        assert client.app.state.code_runner is None
        status = client.get(PREFIX + "/status", headers=bearer(auth_settings)).json()
    assert status["code_run"]["enabled"] is False


@pytest.mark.parametrize(
    ("runner", "prompt", "offered"),
    [
        (stub(True), STD_PROMPT, True),
        (stub(False, "venv_stale"), STD_PROMPT, False),
        (None, STD_PROMPT, False),
        (stub(True), "Thủ đô của Pháp là gì?", False),
        (stub(True), "123456 + 654321 bằng bao nhiêu?", False),
        (stub(True), "Python là gì?", False),
    ],
    ids=["ready", "stale", "off", "plain-question", "arithmetic", "about-python"],
)
def test_code_run_is_offered_only_when_ready_and_requested(
    auth_settings, tmp_path, monkeypatch, runner, prompt, offered
):
    client, inference = agent_client(
        tmp_path, monkeypatch, [answer("Xong.")], documents=False, image=False
    )
    with client:
        client.app.state.code_runner = runner
        response = client.post(
            PREFIX + "/chat/stream",
            headers=bearer(auth_settings),
            json={"messages": [{"role": "user", "content": prompt}]},
        )
    assert response.status_code == 200, response.text
    assert ("code.run" in inference.catalogs[0]) is offered
