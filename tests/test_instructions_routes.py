"""ADR-207 §6.1/§8: the AEVRA.md routes and the chat workspace_id admission checks."""

import hashlib
import logging
from uuid import uuid4

import pytest

from src.application.services.harness_instructions import (
    EMPTY_SHA256,
    MAX_INSTRUCTIONS_BYTES,
)
from tests.test_memory_routes import state_client
from tests.test_product_harness import (
    PREFIX,
    UI_HEADERS,
    bearer,
    pair,
    planning_app,
    planning_client,
)


@pytest.fixture
def instructions_client(auth_settings, tmp_path):
    with state_client(tmp_path) as client:
        yield client, auth_settings


def code(response):
    return response.json()["detail"]["code"]


def put(client, settings, text, base=None, index=0):
    body = {"text": text}
    if base is not None:
        body["sha256_base"] = base
    return client.put(
        PREFIX + "/instructions", headers=bearer(settings, index), json=body
    )


def test_absent_then_written_then_cleared(instructions_client):
    client, settings = instructions_client
    response = client.get(PREFIX + "/instructions", headers=bearer(settings))
    assert response.status_code == 200
    body = response.json()
    assert body["global"]["state"] == "absent" and body["global"]["text"] == ""
    assert body["workspace"] is None and body["migrated_from_browser"] is False
    written = put(client, settings, "Trả lời ngắn gọn.", base=EMPTY_SHA256)
    assert written.status_code == 200
    view = written.json()
    assert view["state"] == "ok" and view["text"] == "Trả lời ngắn gọn."
    assert view["sha256"] == hashlib.sha256("Trả lời ngắn gọn.".encode()).hexdigest()
    assert view["max_bytes"] == MAX_INSTRUCTIONS_BYTES
    cleared = put(client, settings, "   \n", base=view["sha256"])
    assert cleared.status_code == 200 and cleared.json()["state"] == "absent"


def test_stale_base_is_a_conflict(instructions_client):
    client, settings = instructions_client
    first = put(client, settings, "Một").json()
    put(client, settings, "Hai", base=first["sha256"])
    stale = put(client, settings, "Ba", base=first["sha256"])
    assert stale.status_code == 409 and code(stale) == "instructions_changed"
    current = client.get(PREFIX + "/instructions", headers=bearer(settings)).json()
    assert current["global"]["text"] == "Hai"


def test_size_boundary(instructions_client):
    client, settings = instructions_client
    assert put(client, settings, "a" * MAX_INSTRUCTIONS_BYTES).status_code == 200
    large = put(client, settings, "a" * (MAX_INSTRUCTIONS_BYTES + 1))
    assert large.status_code == 413 and code(large) == "instructions_too_large"
    # Multi-byte text counts bytes, not characters.
    wide = put(client, settings, "ư" * (MAX_INSTRUCTIONS_BYTES // 2 + 1))
    assert wide.status_code == 413


@pytest.mark.parametrize(
    "path,body",
    [
        ("/instructions", {"text": "x", "sha256_base": "nothex"}),
        ("/instructions", {"text": 3}),
        ("/instructions", {"text": "x", "extra": True}),
        ("/instructions/migrate", {"text": ""}),
    ],
)
def test_invalid_bodies_are_instructions_input_invalid(instructions_client, path, body):
    client, settings = instructions_client
    method = client.put if path == "/instructions" else client.post
    response = method(PREFIX + path, headers=bearer(settings), json=body)
    assert (
        response.status_code == 422 and code(response) == "instructions_input_invalid"
    )


def test_migration_is_idempotent_and_never_overwrites(instructions_client):
    client, settings = instructions_client
    path = PREFIX + "/instructions/migrate"
    first = client.post(path, headers=bearer(settings), json={"text": "Xưng tôi."})
    assert first.status_code == 200 and first.json() == {"migrated": True}
    again = client.post(path, headers=bearer(settings), json={"text": "Khác."})
    assert again.json() == {"migrated": False, "reason": "instructions_present"}
    body = client.get(PREFIX + "/instructions", headers=bearer(settings)).json()
    assert body["global"]["text"] == "Xưng tôi."
    assert body["migrated_from_browser"] is True
    # Another owner keeps an independent file.
    other = client.get(PREFIX + "/instructions", headers=bearer(settings, 1)).json()
    assert other["global"]["state"] == "absent"
    assert other["migrated_from_browser"] is False


def test_browser_session_writes_need_csrf(instructions_client):
    client, settings = instructions_client
    assert client.get(PREFIX + "/instructions").status_code == 401
    pair(client, settings)
    body = {"text": "Dùng tiếng Việt."}
    refused = client.put(
        PREFIX + "/instructions",
        headers={"Origin": "http://127.0.0.1:7090"},
        json=body,
    )
    assert refused.status_code == 403
    accepted = client.put(PREFIX + "/instructions", headers=UI_HEADERS, json=body)
    assert accepted.status_code == 200 and accepted.json()["text"] == body["text"]


def test_no_state_dir_is_unavailable(auth_settings, tmp_path):
    with state_client(tmp_path, state=False) as client:
        response = client.get(PREFIX + "/instructions", headers=bearer(auth_settings))
        assert response.status_code == 503
        assert code(response) == "instructions_unavailable"


def test_audit_logs_carry_no_instruction_text(instructions_client, caplog):
    client, settings = instructions_client
    caplog.set_level(logging.DEBUG)
    put(client, settings, "Mật danh Phượng Hoàng")
    client.get(PREFIX + "/instructions", headers=bearer(settings))
    assert "Phượng" not in caplog.text


def chat_body(workspace_id):
    return {
        "messages": [{"role": "user", "content": "Xin chào"}],
        "workspace_id": str(workspace_id),
    }


def test_workspace_preview_and_chat_admission(auth_settings, tmp_path):
    owner = auth_settings["principals"][0]
    history = tmp_path / "state"
    history.mkdir(mode=0o700)
    app, spec = planning_app(tmp_path, owner, history)
    (tmp_path / "repo" / "AEVRA.md").write_text("Dự án dùng Python 3.12.")
    with planning_client(app) as client:
        headers = bearer(auth_settings)
        preview = client.get(
            PREFIX + "/instructions",
            headers=headers,
            params={"workspace_id": str(spec.workspace_id)},
        )
        assert preview.status_code == 200
        workspace = preview.json()["workspace"]
        assert workspace["state"] == "ok" and workspace["editable"] is False
        assert workspace["text"] == "Dự án dùng Python 3.12."
        unknown = client.get(
            PREFIX + "/instructions",
            headers=headers,
            params={"workspace_id": str(uuid4())},
        )
        assert unknown.status_code == 404 and code(unknown) == "workspace_not_found"
        foreign = client.get(
            PREFIX + "/instructions",
            headers=bearer(auth_settings, 1),
            params={"workspace_id": str(spec.workspace_id)},
        )
        assert foreign.status_code == 404
        bad = client.get(
            PREFIX + "/instructions", headers=headers, params={"workspace_id": "x"}
        )
        assert bad.status_code == 422
        inference = app.state.product_harness.inference
        answered = client.post(
            PREFIX + "/chat", headers=headers, json=chat_body(spec.workspace_id)
        )
        assert answered.status_code == 200
        assert "Dự án dùng Python 3.12." in inference.calls[-1][1]["instructions"]
        calls = len(inference.calls)
        refused = client.post(
            PREFIX + "/chat", headers=headers, json=chat_body(uuid4())
        )
        assert refused.status_code == 404 and code(refused) == "workspace_not_found"
        assert len(inference.calls) == calls


def test_chat_workspace_without_workspace_service_is_503(auth_settings, tmp_path):
    with state_client(tmp_path) as client:
        inference = client.app.state.product_harness.inference
        response = client.post(
            PREFIX + "/chat", headers=bearer(auth_settings), json=chat_body(uuid4())
        )
        assert response.status_code == 503 and code(response) == "workspace_unavailable"
        assert inference.calls == []


def test_workspace_preview_without_workspace_service_is_503(auth_settings, tmp_path):
    # The preview must refuse exactly what chat refuses, or the web gate accepts a
    # workspace_id that every later chat turn is then refused for.
    with state_client(tmp_path) as client:
        response = client.get(
            PREFIX + "/instructions",
            headers=bearer(auth_settings),
            params={"workspace_id": str(uuid4())},
        )
        assert response.status_code == 503 and code(response) == "workspace_unavailable"
        plain = client.get(PREFIX + "/instructions", headers=bearer(auth_settings))
        assert plain.status_code == 200 and plain.json()["workspace"] is None
