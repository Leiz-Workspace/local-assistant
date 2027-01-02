"""ADR-207 §6.1: the owner memory routes, their errors and the /status memory capability."""

import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.harness.main import compose
from apps.harness.routes import CAPABILITY_REASONS
from src.application.services.harness_memory import MAX_ENTRIES
from tests.test_product_harness import (
    PREFIX,
    UI_HEADERS,
    FixtureInference,
    bearer,
    fixture_assets,
    pair,
)


def state_client(tmp_path, *, state=True):
    root = None
    if state:
        root = tmp_path / "state"
        root.mkdir(mode=0o700)
    app = compose(
        FastAPI(),
        inference=FixtureInference(),
        asset_root=fixture_assets(tmp_path),
        history_dir=root,
    )
    return TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    )


@pytest.fixture
def memory_client(auth_settings, tmp_path):
    with state_client(tmp_path) as client:
        yield client, auth_settings


def add(client, settings, text="Tên là Leiz", kind="about_user", index=0):
    return client.post(
        PREFIX + "/memory/entries",
        headers=bearer(settings, index),
        json={"text": text, "kind": kind},
    )


def code(response):
    return response.json()["detail"]["code"]


def test_get_memory_without_state_reports_disabled(auth_settings, tmp_path):
    with state_client(tmp_path, state=False) as client:
        response = client.get(PREFIX + "/memory", headers=bearer(auth_settings))
        assert response.status_code == 200
        assert response.json() == {"enabled": False}
        refused = add(client, auth_settings)
        assert refused.status_code == 503 and code(refused) == "memory_unavailable"
        status = client.get(PREFIX + "/status", headers=bearer(auth_settings)).json()
        assert status["memory"]["reason"] == "missing_service"


def test_empty_memory_body_shape(memory_client):
    client, settings = memory_client
    response = client.get(PREFIX + "/memory", headers=bearer(settings))
    assert response.status_code == 200
    body = response.json()
    assert body["enabled"] is True and body["schema_version"] == 2
    assert body["entries"] == [] and body["proposals"] == []
    assert body["settings"] == {"use_memory": True, "auto_save": True}
    assert body["summary"]["stale"] is False and body["summary"]["state"] == "idle"
    assert body["limits"]["max_entries"] == MAX_ENTRIES
    assert body["prompt"] == {
        "chars": 0,
        "entries_included": 0,
        "summary_included": False,
    }
    assert body["auto_save_available"] is True
    assert body["evidence_only"] is True


def test_add_patch_delete_and_revision_conflicts(memory_client):
    client, settings = memory_client
    created = add(client, settings)
    assert created.status_code == 201
    entry = created.json()["entry"]
    assert entry["text"] == "Tên là Leiz" and entry["origin"] == "owner_edit"
    path = PREFIX + "/memory/entries/" + entry["id"]
    patched = client.patch(
        path, headers=bearer(settings), json={"kind": "preference", "rev": entry["rev"]}
    )
    assert patched.status_code == 200
    assert patched.json()["entry"]["kind"] == "preference"
    stale = client.patch(
        path, headers=bearer(settings), json={"text": "Khác", "rev": entry["rev"]}
    )
    assert stale.status_code == 409 and code(stale) == "memory_entry_changed"
    deleted = client.delete(path, headers=bearer(settings))
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True
    again = client.delete(path, headers=bearer(settings))
    assert again.status_code == 404 and code(again) == "memory_entry_not_found"
    body = client.get(PREFIX + "/memory", headers=bearer(settings)).json()
    assert body["entries"] == [] and body["revision"] == deleted.json()["revision"]


def test_a_note_is_added_edited_and_emptied(memory_client):
    client, settings = memory_client
    body = {"text": "Ăn chay", "kind": "preference", "body": "Từ 2020.\n\n- trừ Tết"}
    created = client.post(
        PREFIX + "/memory/entries", headers=bearer(settings), json=body
    )
    assert (
        created.status_code == 201 and created.json()["entry"]["body"] == body["body"]
    )
    path = PREFIX + "/memory/entries/" + created.json()["entry"]["id"]
    patched = client.patch(path, headers=bearer(settings), json={"body": "", "rev": 1})
    assert patched.status_code == 200 and patched.json()["entry"]["body"] == ""
    long = client.patch(
        path, headers=bearer(settings), json={"body": "a" * 2001, "rev": 2}
    )
    assert long.status_code == 422 and code(long) == "memory_note_too_long"
    state = client.get(PREFIX + "/memory", headers=bearer(settings)).json()
    assert state["limits"]["max_note_chars"] == 2000 and state["writing"] is False


def test_add_refusals_are_finite(memory_client):
    client, settings = memory_client
    secret = add(client, settings, "mật khẩu wifi là hunter2-correct-horse")
    assert secret.status_code == 422 and code(secret) == "memory_secret_refused"
    long = add(client, settings, "a" * 501)
    assert long.status_code == 422 and code(long) == "memory_entry_too_long"
    assert add(client, settings, "a" * 500).status_code == 201
    duplicate = add(client, settings, "a" * 500)
    assert duplicate.status_code == 409 and code(duplicate) == "memory_entry_duplicate"


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("post", "/memory/entries", {"text": "x", "kind": "secret"}),
        ("post", "/memory/entries", {"text": "", "kind": "fact"}),
        ("post", "/memory/entries", {"text": "x", "kind": "fact", "extra": 1}),
        (
            "patch",
            "/memory/entries/" + "55d3231c-de6b-468c-8834-691d85051615",
            {"rev": 1},
        ),
        (
            "patch",
            "/memory/entries/" + "2bfd78f4-b4a3-4296-bfb0-7c3fa3abbae0",
            {"text": "x", "rev": 0},
        ),
        ("patch", "/memory/entries/not-a-uuid", {"text": "x", "rev": 1}),
        ("put", "/memory/settings", {"use_memory": "yes", "auto_save": True}),
        ("put", "/memory/settings", {"use_memory": True}),
        ("post", "/memory/reset", {"confirm": "x" * 17}),
    ],
)
def test_invalid_bodies_are_memory_input_invalid(memory_client, method, path, body):
    client, settings = memory_client
    response = getattr(client, method)(
        PREFIX + path, headers=bearer(settings), json=body
    )
    assert response.status_code == 422
    assert code(response) == "memory_input_invalid"


def test_settings_and_status_reasons(memory_client):
    client, settings = memory_client
    status = client.get(PREFIX + "/status", headers=bearer(settings)).json()["memory"]
    assert status["reason"] == "harness_store" and status["chat"] is True
    assert status["entries"] == 0 and status["store"] == "harness"
    response = client.put(
        PREFIX + "/memory/settings",
        headers=bearer(settings),
        json={"use_memory": False, "auto_save": False},
    )
    assert response.status_code == 200
    assert response.json()["settings"] == {"use_memory": False, "auto_save": False}
    status = client.get(PREFIX + "/status", headers=bearer(settings)).json()["memory"]
    assert status["reason"] == "memory_off" and status["chat"] is False
    assert status["reason"] in CAPABILITY_REASONS


def test_corrupt_document_is_store_error_and_never_overwritten(memory_client, caplog):
    client, settings = memory_client
    owner = settings["principals"][0]
    assert add(client, settings, "Thích trà").status_code == 201
    path = client.app.state.memory_store.path(owner)
    path.write_text("{not json")
    caplog.set_level(logging.WARNING)
    status = client.get(PREFIX + "/status", headers=bearer(settings)).json()["memory"]
    assert status["reason"] == "store_error" and status["reason"] in CAPABILITY_REASONS
    refused = client.get(PREFIX + "/memory", headers=bearer(settings))
    assert refused.status_code == 503 and code(refused) == "memory_corrupt"
    assert add(client, settings, "Mới").status_code == 503
    assert path.read_text() == "{not json"
    assert "Thích trà" not in caplog.text


def test_reset_requires_confirmation_and_keeps_settings(memory_client):
    client, settings = memory_client
    add(client, settings)
    add(client, settings, "Dùng Python", "preference")
    client.put(
        PREFIX + "/memory/settings",
        headers=bearer(settings),
        json={"use_memory": True, "auto_save": False},
    )
    unconfirmed = client.post(
        PREFIX + "/memory/reset", headers=bearer(settings), json={}
    )
    assert unconfirmed.status_code == 422
    assert code(unconfirmed) == "memory_reset_confirm_required"
    reset = client.post(
        PREFIX + "/memory/reset", headers=bearer(settings), json={"confirm": "reset"}
    )
    assert reset.status_code == 200 and reset.json()["deleted"] == 2
    body = client.get(PREFIX + "/memory", headers=bearer(settings)).json()
    assert body["entries"] == [] and body["settings"]["auto_save"] is False


@pytest.mark.parametrize("path", ["/memory/reviews", "/memory/remember"])
def test_whole_file_endpoints_are_retired(memory_client, path):
    client, settings = memory_client
    response = client.post(PREFIX + path, headers=bearer(settings), json={})
    assert response.status_code == 410 and code(response) == "memory_endpoint_retired"


def test_owners_are_isolated(memory_client):
    client, settings = memory_client
    entry = add(client, settings).json()["entry"]
    other = client.get(PREFIX + "/memory", headers=bearer(settings, 1)).json()
    assert other["entries"] == []
    path = PREFIX + "/memory/entries/" + entry["id"]
    foreign = client.patch(
        path, headers=bearer(settings, 1), json={"text": "x", "rev": entry["rev"]}
    )
    assert foreign.status_code == 404 and code(foreign) == "memory_entry_not_found"
    assert client.delete(path, headers=bearer(settings, 1)).status_code == 404
    mine = client.get(PREFIX + "/memory", headers=bearer(settings)).json()
    assert [item["id"] for item in mine["entries"]] == [entry["id"]]


def test_routes_require_authentication_and_browser_csrf(memory_client):
    client, settings = memory_client
    assert client.get(PREFIX + "/memory").status_code == 401
    body = {"text": "Thích cà phê", "kind": "preference"}
    pair(client, settings)
    missing_marker = {"Origin": "http://127.0.0.1:7090"}
    refused = client.post(PREFIX + "/memory/entries", headers=missing_marker, json=body)
    assert refused.status_code == 403
    created = client.post(PREFIX + "/memory/entries", headers=UI_HEADERS, json=body)
    assert created.status_code == 201
    listed = client.get(PREFIX + "/memory", headers=UI_HEADERS).json()
    assert [item["text"] for item in listed["entries"]] == ["Thích cà phê"]


def test_route_audit_logs_carry_no_memory_text(memory_client, caplog):
    client, settings = memory_client
    caplog.set_level(logging.DEBUG)
    entry = add(client, settings, "Bí danh là Rồng Xanh").json()["entry"]
    client.patch(
        PREFIX + "/memory/entries/" + entry["id"],
        headers=bearer(settings),
        json={"text": "Bí danh là Rồng Đỏ", "rev": entry["rev"]},
    )
    client.get(PREFIX + "/memory", headers=bearer(settings))
    assert "Rồng" not in caplog.text
